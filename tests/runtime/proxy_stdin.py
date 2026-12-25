"""An attach to the proxy's stdin, as the engine gives it: each line written is
taken by the proxy's own code, and its answer comes back framed as stdout."""

import asyncio
import json
from unittest.mock import Mock

from hostbox.egress import control
from hostbox.egress.proxy import Proxy


def attached(proxy: Proxy, taken: list | None = None):
    reader, kept = asyncio.StreamReader(), bytearray()

    def write(data: bytes) -> None:
        kept.extend(data)
        *lines, rest = bytes(kept).split(b"\n")
        kept[:] = rest
        for line in filter(bytes.strip, lines):
            said = control.taken(proxy, line)
            if taken is not None and b'"ok"' in said:
                taken.append(json.loads(line)["policy"])
            reader.feed_data(b"\1\0\0\0" + len(said).to_bytes(4, "big") + said)

    return reader, Mock(write=write)
