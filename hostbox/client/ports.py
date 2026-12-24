"""Relay traffic between a local connection and a guest port."""

import asyncio

from websockets.asyncio.client import connect

from hostbox.client.client import Client


async def carry(client: Client, machine: str, port: int, reader, writer) -> None:
    """One local connection, on a ticket of its own."""

    async def outward(ws) -> None:
        while data := await reader.read(2**16):
            await ws.send(data)

    async def inward(ws) -> None:
        async for data in ws:
            writer.write(data if isinstance(data, bytes) else b"")
            await writer.drain()

    try:
        asked = await asyncio.to_thread(client.access, machine, port)
        address, dial = client.socket(asked["url"])
        offered = ["hostbox-port.v1", f"hostbox-ticket.{asked['ticket']}"]
        async with connect(address, subprotocols=offered, proxy=None, **dial) as ws:
            pumps = [asyncio.create_task(p) for p in (outward(ws), inward(ws))]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for pump in pumps:
                pump.cancel()
    finally:
        writer.close()
