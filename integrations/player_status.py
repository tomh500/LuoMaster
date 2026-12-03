"""Read-only LuoMaster player counts from registered BungeeCord proxies."""

import asyncio
import json
import os
from pathlib import Path
import struct
import sys
import time


def varint(number):
    data = bytearray()
    while number > 127:
        data.append((number & 127) | 128)
        number >>= 7
    data.append(number)
    return bytes(data)


async def read_varint(reader):
    value = 0
    for shift in range(0, 21, 7):
        byte = (await reader.readexactly(1))[0]
        value |= (byte & 127) << shift
        if byte < 128:
            return value, shift // 7 + 1
    raise ValueError("oversized status packet length")


async def proxy_players(host, port):
    address = host.encode("idna")
    handshake = b"\x00" + varint(0xffffffff) + varint(len(address)) + address + struct.pack(">H", port) + b"\x01"
    async with asyncio.timeout(2):
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(varint(len(handshake)) + handshake + b"\x01\x00")
            await writer.drain()
            packet_size, _ = await read_varint(reader)
            if not 3 <= packet_size <= 131072 or await reader.readexactly(1) != b"\x00":
                raise ValueError("invalid status packet")
            json_size, prefix_size = await read_varint(reader)
            if json_size != packet_size - 1 - prefix_size:
                raise ValueError("invalid status payload length")
            players = json.loads(await reader.readexactly(json_size))["players"]
            online, capacity = players["online"], players["max"]
            if any(type(value) is not int or not 0 <= value <= 100000 for value in (online, capacity)):
                raise ValueError("invalid proxy player counts")
            return online, capacity
        finally:
            writer.close()


def load_proxies(path):
    proxies = json.loads(path.read_text(encoding="utf-8"))["proxies"]
    if not isinstance(proxies, dict) or not 1 <= len(proxies) <= 32:
        raise ValueError("configure between 1 and 32 BungeeCord proxies")
    addresses = []
    for proxy in proxies.values():
        host, port = proxy["host"], proxy["port"]
        if not isinstance(host, str) or not 1 <= len(host.encode("idna")) <= 253 or any(c.isspace() for c in host):
            raise ValueError("invalid proxy host")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("invalid proxy port")
        addresses.append((host, port))
    if len(set(addresses)) != len(addresses):
        raise ValueError("duplicate proxy address")
    return addresses


async def total_players(proxies):
    results = await asyncio.gather(*(proxy_players(*proxy) for proxy in proxies), return_exceptions=True)
    unavailable = sum(isinstance(result, Exception) for result in results)
    if unavailable:
        return {"error": "proxy_unavailable", "proxy_count": len(proxies), "unavailable_proxies": unavailable}
    return {"online_players": sum(online for online, _ in results),
            "max_players": sum(capacity for _, capacity in results),
            "proxy_count": len(proxies)}


async def serve(socket_path, proxies):
    revision = {"commit": os.environ["LUOMASTER_GIT_COMMIT"],
                "count": int(os.environ["LUOMASTER_GIT_COMMIT_COUNT"])}
    lock = asyncio.Lock()
    status = {}
    expires_at = 0

    async def handle(reader, writer):
        nonlocal status, expires_at
        try:
            async with asyncio.timeout(3):
                if await reader.readexactly(8) != b"players\n":
                    return
                async with lock:
                    if time.monotonic() >= expires_at:
                        status = await total_players(proxies)
                        expires_at = time.monotonic() + 3
                writer.write(json.dumps({**status, "revision": revision}).encode() + b"\n")
                await writer.drain()
        except (OSError, EOFError, TimeoutError):
            pass
        finally:
            writer.close()

    async with await asyncio.start_unix_server(handle, socket_path, limit=1024) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve(sys.argv[1], load_proxies(Path(sys.argv[2]))))
