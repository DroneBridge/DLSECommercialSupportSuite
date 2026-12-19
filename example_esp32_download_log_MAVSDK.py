import argparse
import asyncio
import logging
from contextlib import aclosing, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from mavsdk import System
from mavsdk.log_files import Entry, LogFilesError

# --- Configuration ---
# Your component ID (MAVSDK often uses a fixed client component ID,
# but we can try to set the requested target component ID in the future if needed
# for specific messages. For log retrieval, MAVSDK handles this internally).
MY_COMPONENT_ID = 99
# The connection string for listening on UDP port 14550
CONNECTION_ADDRESS = "udpin://0.0.0.0:14550"
# CONNECTION_ADDRESS = "tcpout://192.168.1.28:5760"

class RetryLogHandler(logging.Handler):
    """Display MAVSDK server warnings and count reported missing-chunk requests.

    This records MAVSDK log messages, not packets; message text varies by version.
    """

    def __init__(self) -> None:
        """Initialize a handler for a single download."""
        super().__init__(logging.DEBUG)
        self.retry_count = 0

    def emit(self, record: logging.LogRecord) -> None:
        """Print retry messages and other warnings emitted by the server logging thread."""
        message = record.getMessage()
        if "requesting missing chunk" in message.lower():
            self.retry_count += 1
            print(f"\nMAVSDK missing-chunk request #{self.retry_count}: {message}", flush=True)
        elif record.levelno >= logging.WARNING:
            print(f"\nMAVSDK {record.levelname}: {message}", flush=True)


async def connect_and_list(drone: System, address: str) -> list[Entry]:
    """Connect to the bridge, wait for a vehicle, and return its log entries."""
    print(f"Connecting to {address}...")
    await drone.connect(system_address=address)
    async with aclosing(drone.core.connection_state()) as states:
        async for state in states:
            if state.is_connected:
                return await drone.log_files.get_entries()
    raise ConnectionError("MAVSDK closed the connection stream before detecting a vehicle.")


async def download_log(drone: System, entry: Entry, output: Path, timeout: float) -> None:
    """Report throughput and MAVSDK retry logs; propagate errors without publishing a partial file."""
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading log {entry.id} ({entry.size_bytes:,} bytes) to {output}")

    with TemporaryDirectory(prefix=".log-download-", dir=output.parent) as temp_dir:
        partial = Path(temp_dir) / output.name

        received_bytes = 0.0

        async def receive() -> None:
            """Track estimated received bytes from MAVSDK and close the stream when it ends."""
            nonlocal received_bytes
            async with aclosing(drone.log_files.download_log_file(entry, str(partial))) as updates:
                async for update in updates:
                    if 0.0 <= update.progress <= 1.0:
                        received_bytes = max(received_bytes, update.progress * entry.size_bytes)

        async def report_speed(started: float) -> None:
            """Print progress and estimated file throughput over each one-second interval."""
            last_report = started
            last_bytes = 0.0
            while True:
                await asyncio.sleep(1)
                now = perf_counter()
                current_bytes = received_bytes
                speed = (current_bytes - last_bytes) * 8 / (now - last_report) / 1000
                print(f"\r{current_bytes / entry.size_bytes:6.1%}  {speed:7.1f} kbit/s", end="", flush=True)
                last_report = now
                last_bytes = current_bytes

        print(f"{0:6.1%}  {0:7.1f} kbit/s", end="", flush=True)
        started = perf_counter()
        reporter = asyncio.create_task(report_speed(started))
        server_logger = logging.getLogger("mavsdk_server")
        retry_handler = RetryLogHandler()
        previous_level, previous_propagate = server_logger.level, server_logger.propagate
        server_logger.setLevel(logging.DEBUG)
        server_logger.propagate = False
        server_logger.addHandler(retry_handler)
        try:
            await asyncio.wait_for(receive(), timeout=timeout)
            elapsed = perf_counter() - started
        finally:
            reporter.cancel()
            with suppress(asyncio.CancelledError):
                await reporter
            server_logger.removeHandler(retry_handler)
            server_logger.setLevel(previous_level)
            server_logger.propagate = previous_propagate
            print(f"\nMAVSDK reported missing-chunk requests: {retry_handler.retry_count} "
                  "(depends on server log messages)", flush=True)
        downloaded = partial.stat().st_size
        if downloaded != entry.size_bytes:
            raise OSError(f"Download incomplete: received {downloaded:,} of {entry.size_bytes:,} bytes.")

        # Reserve the destination exclusively before publishing the verified file.
        output.open("xb").close()
        try:
            partial.replace(output)
        except OSError:
            output.unlink()
            raise

    print(f"Downloaded {downloaded:,} bytes in {elapsed:.2f} s")
    print(f"Average file throughput: {downloaded * 8 / elapsed / 1000:.1f} kbit/s")


async def get_log_files(
    address: str = CONNECTION_ADDRESS,
    log_id: int | None = None,
    output: Path | None = None,
    download_timeout: float = 900,
) -> None:
    """List FC logs and download the requested ID, or the highest non-empty ID by default."""
    drone = System()
    try:
        log_list = await asyncio.wait_for(connect_and_list(drone, address), timeout=30)
    except asyncio.TimeoutError as exc:
        raise TimeoutError("Connecting and listing logs timed out after 30 seconds.") from exc

    if not log_list:
        print("The flight controller reported no log entries.")
        return

    print(f"Found {len(log_list)} log files:")
    for entry in log_list:
        print(f"  ID {entry.id:<5} {entry.size_bytes / (1024 * 1024):.2f} MiB   {entry.date}")

    if log_id is None:
        selected = max((entry for entry in log_list if entry.size_bytes > 0),
                       key=lambda entry: entry.id, default=None)
    else:
        selected = next((entry for entry in log_list if entry.id == log_id), None)
    if selected is None or selected.size_bytes <= 0:
        requested = "the listed logs" if log_id is None else f"log ID {log_id}"
        raise ValueError(f"No downloadable data for {requested}.")

    destination = (output or Path(f"log-{selected.id}.bin")).absolute()
    try:
        await download_log(drone, selected, destination, download_timeout)
    except asyncio.TimeoutError as exc:
        raise TimeoutError(f"Log {selected.id} download timed out after {download_timeout:g} seconds.") from exc


def main() -> int:
    """Parse command-line options and return a nonzero exit status on transfer failure."""
    parser = argparse.ArgumentParser(description="Download a flight-controller log and measure file throughput.")
    parser.add_argument("--address", default=CONNECTION_ADDRESS, help="MAVSDK connection URL (default: %(default)s)")
    parser.add_argument("--log-id", type=int, help="Log ID to download (default: highest non-empty ID)")
    parser.add_argument("--output", type=Path, help="Destination file (default: log-<ID>.bin)")
    parser.add_argument("--download-timeout", type=int, default=900, metavar="SECONDS",
                        help="Maximum transfer time (default: %(default)s seconds)")
    args = parser.parse_args()
    if args.download_timeout <= 0:
        parser.error("--download-timeout must be positive")

    try:
        asyncio.run(get_log_files(args.address, args.log_id, args.output, args.download_timeout))
    except (LogFilesError, OSError, ValueError) as exc:
        print(f"Log retrieval failed: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\nProgram stopped by user.")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
