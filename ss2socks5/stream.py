import asyncio


async def wait_closed(
    writer: asyncio.StreamWriter, timeout: float = 1.0, *, abort_on_timeout: bool = True,
) -> None:
    if not writer.is_closing():
        writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout)
    except TimeoutError:
        if abort_on_timeout:
            writer.transport.abort()
    except asyncio.CancelledError:
        writer.transport.abort()
        raise
    except OSError:
        # The transport has already closed with a socket error.
        pass
