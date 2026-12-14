#!/usr/bin/env python3
"""Per-player NAT diagnostics: classify_nat and the relay's mapping check.

A cone player's relay traffic arrives from the ip:port its UDP probe
reported; a symmetric player's arrives from another port. Uses RFC 5737
addresses for the pure checks and loopback for the relay run.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import (BZRRelayProtocol, BZRWebSocketServer, ServerState, UserSession,  # noqa: E402
                    build_lobbies_payload, classify_nat)


class Peer(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.transport = None
        self.received: asyncio.Queue = asyncio.Queue()

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data, addr) -> None:
        self.received.put_nowait((data, addr))


class FakeWS:
    def __init__(self) -> None:
        self.messages = []

    async def send(self, payload) -> None:
        self.messages.append(json.loads(payload))

    def route_for(self, user_id):
        return [m["data"] for m in self.messages
                if m["type"] == "OnP2PRoute" and m["data"]["player"] == user_id][-1]


def pure_checks() -> None:
    s = UserSession("U1", wan_address="", lan_addresses=[])
    assert classify_nat(s) == "unknown"
    s = UserSession("U2", wan_address="198.51.100.7:3658", lan_addresses=["198.51.100.7:3658"])
    assert classify_nat(s) == "open"
    s = UserSession("U3", wan_address="198.51.100.7:3658", lan_addresses=["192.168.1.4"])
    assert classify_nat(s) == "nat"
    s.nat_mapping = "same"
    assert classify_nat(s) == "cone"
    s.nat_mapping = "port-changed"
    assert classify_nat(s) == "symmetric"
    s.nat_mapping = "ip-changed"
    assert classify_nat(s) == "symmetric"
    print("PASS - classify_nat labels")


async def relay_checks() -> None:
    logging.basicConfig(level=logging.CRITICAL)
    logger = logging.getLogger("nat-diag-test")
    state = ServerState(logger)
    relay = BZRRelayProtocol(logger, state, pair_ports=True)
    loop = asyncio.get_running_loop()
    await loop.create_datagram_endpoint(lambda: relay, local_addr=("127.0.0.1", 0))
    server = BZRWebSocketServer(state, logger, relay_protocol=relay)
    peers = []
    try:
        sessions = []
        for index in range(2):
            # Distinct loopback IPs, so the relay can tell the players apart by IP.
            ip = f"127.0.0.{index + 1}"
            transport, peer = await loop.create_datagram_endpoint(Peer, local_addr=(ip, 0))
            peers.append(peer)
            port = transport.get_extra_info("sockname")[1]
            # Player 1 advertises a probe mapping its relay traffic won't match.
            advertised = port if index == 0 else (port % 60000) + 1024
            session = UserSession(f"PLAYER_{index}", name=f"Player {index}", player_name=f"Player {index}",
                                  current_lobby_id=5, wan_address=f"{ip}:{advertised}",
                                  lan_addresses=["192.168.1.10"], ws=FakeWS())
            sessions.append(session)
            state.sessions_by_user_id[session.user_id] = session
            state.sessions_by_ws[session.ws] = session

        assert [classify_nat(s) for s in sessions] == ["nat", "nat"]
        await asyncio.gather(
            server.handle_p2p_signal(sessions[0], {"player": sessions[1].user_id}, route=True),
            server.handle_p2p_signal(sessions[1], {"player": sessions[0].user_id}, route=True),
        )
        relay_port = sessions[0].ws.route_for(sessions[1].user_id)["port"]
        payload = b"\xc0" + bytes(17) + b"nat-test"
        # The symmetric side speaks first, so the relay learns its real port.
        peers[1].transport.sendto(payload, ("127.0.0.1", relay_port))
        data, _ = await asyncio.wait_for(peers[0].received.get(), 2)
        assert data == payload
        peers[0].transport.sendto(payload, ("127.0.0.1", relay_port))
        data, _ = await asyncio.wait_for(peers[1].received.get(), 2)
        assert data == payload
        await asyncio.sleep(0.05)

        assert classify_nat(sessions[0]) == "cone", sessions[0].nat_mapping
        assert classify_nat(sessions[1]) == "symmetric", sessions[1].nat_mapping
        counts = state.metrics()["natTypes"]
        assert counts["cone"] == 1 and counts["symmetric"] == 1, counts
        users = {u["id"]: u for u in build_lobbies_payload(state)["users"]}
        assert users["PLAYER_0"]["nat"] == "cone" and users["PLAYER_1"]["nat"] == "symmetric"
        assert sum("symmetric NAT" in line for line in state.stdout_history) == 1
        # Repeat traffic from the same mapping does not log again.
        peers[1].transport.sendto(payload, ("127.0.0.1", relay_port))
        await asyncio.sleep(0.05)
        assert sum("symmetric NAT" in line for line in state.stdout_history) == 1
        print("PASS - relay marks cone vs symmetric players and logs once")
    finally:
        relay.close()
        for peer in peers:
            peer.transport.close()
        await asyncio.sleep(0.05)


if __name__ == "__main__":
    pure_checks()
    asyncio.run(relay_checks())
    print("All NAT diagnostics checks passed")
