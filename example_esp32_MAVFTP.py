"""Download or upload a flight-controller file with MAVFTP and report throughput.

Examples::

    python example_esp32_MAVFTP.py /APM/LOGS/00000001.BIN \
        --connection udpin:0.0.0.0:14550
    python example_esp32_MAVFTP.py /APM/LOGS/00000001.BIN \
        --connection tcp:192.168.1.105:5760 --output benchmark.bin
    python example_esp32_MAVFTP.py /logs/benchmark.bin \
        --upload-from benchmark.bin --connection udpin:0.0.0.0:14550
    python example_esp32_MAVFTP.py /logs/benchmark.bin \
        --upload-from benchmark.bin --connection tcp:192.168.1.105:5760

The flight controller must expose MAVLink FTP and send MAVLink to the selected
UDP listener, or accept a TCP connection at the configured address. Pymavlink's
MAVFTP ``cmd_get`` buffers downloads while finalizing them, so allow RAM for up
to roughly twice the remote file size during finalization. Uploads use
``cmd_put``, scale their in-flight packet count from recent
``RADIO_STATUS.txbuf`` reports and show the current window on the speed line,
and may leave a partial remote file if interrupted. The controller smooths the
low-water txbuf reading and increases the window gradually as UART headroom
allows. Missing, invalid, or stale reports use one packet in flight. Successful
uploads are validated by comparing local and remote MAVFTP CRC32 values; the
remote server must support ``CalcFileCRC32``.
"""

import argparse
import struct
from idlelib import window
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import perf_counter, time
from typing import Any, Sequence
import zlib

from pymavlink import mavutil
from pymavlink.mavftp import FtpError, MAVFTP, MAVFTPReturn, MAVFTPSettings
from pymavlink.mavftp_op import OP_Ack, OP_CalcFileCRC32, OP_Nack


# DEFAULT_CONNECTION = "udpin:0.0.0.0:14550"
DEFAULT_CONNECTION = "tcp:192.168.1.111:5760"
DEFAULT_CONNECTION_TIMEOUT = 30
DEFAULT_TRANSFER_TIMEOUT = 900
DEFAULT_IDLE_DETECTION_TIME = 3.7

MAX_FTP_PATH_BYTES = 239
MAX_BURST_SIZE = 239
MAX_IN_FLIGHT_PACKETS = 20
BASELINE_IN_FLIGHT_PACKETS = 5
TXBUF_LOW_WATER_DOWN_ALPHA = 0.5
TXBUF_LOW_WATER_UP_ALPHA = 0.05
TXBUF_GROWTH_THRESHOLDS = (
    (30, 10),
    (40, 11),
    (50, 12),
    (60, 13),
    (70, 15),
    (80, 17),
    (90, 20),
)
TXBUF_CRITICAL_THRESHOLD = 10
TXBUF_CRITICAL_REPORTS_TO_DECREASE = 1
TXBUF_LOW_WATER_DOWNSCALE_THRESHOLD = 15
TXBUF_LOW_WATER_RECOVERY_THRESHOLD = 20
TXBUF_LOW_WATER_REPORTS_TO_DECREASE = 4
MIN_SUSTAINED_WINDOW = 6
REPORTS_PER_WINDOW_STEP = 2
TXBUF_REPORT_TIMEOUT = 5.0


def validate_remote_path(remote_path: str) -> None:
    """Validate that a remote path fits the MAVFTP ASCII path field.

    Args:
        remote_path: Flight-controller path to encode in an FTP file request.

    Raises:
        ValueError: If the path is empty, contains NUL/non-ASCII characters, or
            exceeds the MAVFTP payload limit.
    """
    if not remote_path:
        raise ValueError("Remote path must not be empty.")
    if "\x00" in remote_path:
        raise ValueError("Remote path must not contain a NUL character.")
    try:
        encoded_path = remote_path.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("MAVFTP remote paths must contain ASCII characters only.") from exc
    if len(encoded_path) > MAX_FTP_PATH_BYTES:
        raise ValueError(f"Remote path exceeds the MAVFTP limit of {MAX_FTP_PATH_BYTES} bytes.")


def make_ftp_settings(burst_size: int, write_size: int = 80) -> MAVFTPSettings:
    """Create isolated pymavlink MAVFTP settings for a file transfer.

    Args:
        burst_size: Requested file-data payload size, from 1 through 239 bytes.
        write_size: Upload block size in bytes, from 1 through 239 bytes.

    Returns:
        Settings with retry, backlog, and block-size defaults for file transfer.
        The upload queue begins at one packet and is adjusted by ``TxBufferMAVFTP``.
    """
    return MAVFTPSettings(
        [
            ("debug", int, 0),
            ("pkt_loss_tx", int, 0),
            ("pkt_loss_rx", int, 0),
            ("max_backlog", int, 5),
            ("burst_read_size", int, burst_size),
            ("write_size", int, write_size),
            ("write_qsize", int, 1),
            ("idle_detection_time", float, DEFAULT_IDLE_DETECTION_TIME),
            ("read_retry_time", float, 1.0),
            ("retry_time", float, 0.5),
        ]
    )


def calculate_local_crc32(file_path: Path) -> int:
    """Calculate an ArduPilot-compatible CRC32 for a local file.

    Args:
        file_path: Local file whose contents should be checksummed.

    Returns:
        Unsigned CRC32 value compatible with MAVFTP CalcFileCRC32.

    Raises:
        OSError: If the file cannot be opened or read.
    """
    crc = 0xFFFFFFFF
    with file_path.open("rb") as file_handle:
        while chunk := file_handle.read(65536):
            crc = zlib.crc32(chunk, crc)
    return crc ^ 0xFFFFFFFF


class TxBufferMAVFTP(MAVFTP):
    """Scale upload pipelining with smoothed RADIO_STATUS buffer headroom.

    Pymavlink's default MAVFTP implementation has a fixed write queue. This
    subclass receives RADIO_STATUS alongside FTP replies, applies a baseline
    once a valid report arrives, and grows the window in steps when the
    smoothed low-water mark shows sustained headroom. Sustained low headroom
    steps the window down gradually; missing, invalid, or stale status selects
    a one-packet fallback.
    """

    def __init__(
        self,
        *args: Any,
        max_in_flight: int = MAX_IN_FLIGHT_PACKETS,
        crc_timeout: float = DEFAULT_TRANSFER_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        """Initialize an uploader with a one-packet safe starting window.

        Args:
            max_in_flight: Upper limit for unacknowledged upload blocks.
            crc_timeout: Seconds to wait for the flight controller's CRC reply.
            *args: Positional arguments forwarded to ``MAVFTP``.
            **kwargs: Keyword arguments forwarded to ``MAVFTP``.

        Returns:
            None.

        Raises:
            TypeError: If the forwarded arguments are invalid for ``MAVFTP``.
            ValueError: If the window limit is outside 1 through 256 or the
                CRC timeout is not positive and finite.
        """
        if type(max_in_flight) is not int or not 1 <= max_in_flight <= 256:
            raise ValueError("Maximum in-flight packets must be between 1 and 256.")
        if not 0 < crc_timeout < float("inf"):
            raise ValueError("CRC timeout must be positive and finite.")
        self.max_in_flight = max_in_flight
        self.crc_timeout = crc_timeout
        self.last_txbuf: int | None = None
        self.last_txbuf_at: float | None = None
        self.last_txbuf_source: tuple[int, int] | None = None
        self.txbuf_low_watermark: float | None = None
        self.critical_txbuf_reports = 0
        self.low_water_reports = 0
        self.window_adjustment_reports = 0
        self.remote_crc32: int | None = None
        self.current_window = 1
        # MAVFTP.__init__ calls process_ftp_reply during its initial session reset,
        # so the upload-window state must exist before base initialization.
        super().__init__(*args, **kwargs)
        # Do not pipeline until a recent, valid RADIO_STATUS report is received.
        self.ftp_settings.write_qsize = 1
        self.last_txbuf = None
        self.last_txbuf_at = None
        self.last_txbuf_source = None
        self.current_window = 1
        self.txbuf_low_watermark = None
        self.critical_txbuf_reports = 0
        self.low_water_reports = 0
        self.window_adjustment_reports = 0

    def _record_radio_status(self, message: Any) -> None:
        """Store this target's transmit-buffer percentage and receipt time.

        Args:
            message: A decoded MAVLink ``RADIO_STATUS`` message.

        Returns:
            None; reports from other systems are ignored. Invalid values select
            the one-packet fallback. Valid values update a smoothed low-water
            estimate and move the window gradually toward its stepped target.
        """
        if message.get_srcSystem() != self.target_system:
            return

        now = perf_counter()
        previous_status_was_valid = self.last_txbuf is not None
        txbuf = getattr(message, "txbuf", None)
        self.last_txbuf = txbuf if type(txbuf) is int and 0 <= txbuf <= 100 else None
        was_fresh = (
            previous_status_was_valid
            and self.last_txbuf_at is not None
            and now - self.last_txbuf_at <= TXBUF_REPORT_TIMEOUT
        )
        self.last_txbuf_at = now
        self.last_txbuf_source = (message.get_srcSystem(), message.get_srcComponent())

        if self.last_txbuf is None:
            self.current_window = 1
            self.txbuf_low_watermark = None
            self.critical_txbuf_reports = 0
            self.low_water_reports = 0
            self.window_adjustment_reports = 0
            return

        if not was_fresh:
            # Resume at the known-good baseline after startup or a status gap.
            self.current_window = min(BASELINE_IN_FLIGHT_PACKETS, self.max_in_flight)
            # A single idle-time sample can be nearly 100%; seed at the growth
            # threshold and require subsequent reports to prove spare capacity.
            self.txbuf_low_watermark = min(
                float(self.last_txbuf), float(TXBUF_GROWTH_THRESHOLDS[0][0])
            )
            self.critical_txbuf_reports = 0
            self.low_water_reports = 0
            self.window_adjustment_reports = 0
            return

        if self.txbuf_low_watermark is None:
            self.txbuf_low_watermark = float(self.last_txbuf)
        else:
            # Follow falling headroom quickly, but let the low-water estimate
            # recover slowly so one brief idle sample cannot inflate the window.
            alpha = (
                TXBUF_LOW_WATER_DOWN_ALPHA
                if self.last_txbuf < self.txbuf_low_watermark
                else TXBUF_LOW_WATER_UP_ALPHA
            )
            self.txbuf_low_watermark += alpha * (
                self.last_txbuf - self.txbuf_low_watermark
            )

        if self.last_txbuf <= TXBUF_CRITICAL_THRESHOLD:
            self.critical_txbuf_reports += 1
        else:
            self.critical_txbuf_reports = 0

        if self.txbuf_low_watermark <= TXBUF_LOW_WATER_DOWNSCALE_THRESHOLD:
            self.low_water_reports += 1
        elif self.txbuf_low_watermark >= TXBUF_LOW_WATER_RECOVERY_THRESHOLD:
            self.low_water_reports = 0

        target_window = min(BASELINE_IN_FLIGHT_PACKETS, self.max_in_flight)
        if self.txbuf_low_watermark is not None:
            for threshold, candidate_window in TXBUF_GROWTH_THRESHOLDS:
                if self.txbuf_low_watermark >= threshold:
                    target_window = min(candidate_window, self.max_in_flight)

        if self.critical_txbuf_reports >= TXBUF_CRITICAL_REPORTS_TO_DECREASE:
            # Persistent near-full reports back off one packet at a time.
            self.current_window = max(1, self.current_window - 1)
            self.critical_txbuf_reports = 0
            self.low_water_reports = 0
            self.window_adjustment_reports = 0
            return
        if self.low_water_reports >= TXBUF_LOW_WATER_REPORTS_TO_DECREASE:
            # Sustained low headroom reduces the window gradually, with a
            # conservative floor before the stricter near-full rule applies.
            self.low_water_reports = 0
            if self.current_window > MIN_SUSTAINED_WINDOW:
                self.current_window -= 1
                self.window_adjustment_reports = 0
                return
        elif self.current_window < BASELINE_IN_FLIGHT_PACKETS:
            # After sustained critical pressure, do not immediately jump back
            # to nine until the smoothed buffer shows real recovery.
            if self.txbuf_low_watermark < TXBUF_GROWTH_THRESHOLDS[0][0]:
                target_window = self.current_window

        if target_window == self.current_window:
            self.window_adjustment_reports = 0
            return

        self.window_adjustment_reports += 1
        if self.window_adjustment_reports >= REPORTS_PER_WINDOW_STEP:
            direction = 1 if target_window > self.current_window else -1
            self.current_window = min(
                max(self.current_window + direction, 1), self.max_in_flight
            )
            self.window_adjustment_reports = 0

    def _refresh_write_window(self) -> None:
        """Apply the adaptive window and fall back when status becomes stale.

        Returns:
            None; stale reports select one packet and reset the adaptive estimate.
        """
        now = perf_counter()
        report_is_fresh = (
            self.last_txbuf_at is not None
            and now - self.last_txbuf_at <= TXBUF_REPORT_TIMEOUT
        )
        if not report_is_fresh:
            self.current_window = 1
            self.txbuf_low_watermark = None
            self.critical_txbuf_reports = 0
            self.low_water_reports = 0
            self.window_adjustment_reports = 0
        self.ftp_settings.write_qsize = self.current_window

    def upload_window_status(self) -> str:
        """Return the applied window and radio status for the upload speed line.

        Include the latest valid buffer reading, smoothed low-water mark, and
        source when available. Otherwise, describe the one-packet fallback.
        """
        if self.txbuf_low_watermark is not None:
            source = ""
            if self.last_txbuf_source is not None:
                system, component = self.last_txbuf_source
                source = f" from system {system} component {component}"
            status = (
                f"RADIO_STATUS.txbuf={self.last_txbuf}%, "
                f"low-water={self.txbuf_low_watermark:.0f}%{source}"
            )
        elif self.last_txbuf_at is None:
            status = "waiting for RADIO_STATUS.txbuf"
        elif perf_counter() - self.last_txbuf_at > TXBUF_REPORT_TIMEOUT:
            status = "RADIO_STATUS.txbuf is stale"
        else:
            status = "RADIO_STATUS.txbuf is invalid"
        return f"{self.ftp_settings.write_qsize}/{self.max_in_flight} packets ({status})"

    def process_ftp_reply(
        self, operation_name: str, timeout: float = 5
    ) -> MAVFTPReturn:
        """Process FTP replies and radio status while maintaining the write window.

        Args:
            operation_name: Label used by pymavlink for the FTP operation.
            timeout: Maximum seconds to wait, or zero to wait indefinitely.
                CRC requests use the configured CRC timeout instead.

        Returns:
            The last pymavlink FTP result, including timeout results.

        Raises:
            AssertionError: If the timeout conflicts with pymavlink FTP settings.
        """
        if operation_name == "CalcFileCRC32":
            return self._wait_for_crc_reply()

        start_time = time()
        ret = MAVFTPReturn(operation_name, FtpError.Fail)
        recv_timeout = 0.1
        assert timeout == 0 or timeout > self.ftp_settings.idle_detection_time, (
            "timeout must be > settings.idle_detection_time"
        )
        assert recv_timeout < self.ftp_settings.retry_time, (
            "recv_timeout must be < settings.retry_time"
        )

        while True:
            message = self.master.recv_match(
                type=["FILE_TRANSFER_PROTOCOL", "RADIO_STATUS"],
                timeout=recv_timeout,
            )
            if message is not None:
                message_type = message.get_type()
                if message_type == "RADIO_STATUS":
                    self._record_radio_status(message)
                elif operation_name == "TerminateSession":
                    ret = MAVFTPReturn(operation_name, FtpError.Success)
                else:
                    # Preserve pymavlink's FTP reply handling and state machine.
                    ret = self._MAVFTP__mavlink_packet(message)

            self._refresh_write_window()
            if self._MAVFTP__idle_task():
                break
            if timeout > 0 and time() - start_time > timeout:
                ret = MAVFTPReturn(operation_name, FtpError.RemoteReplyTimeout)
                break
        return ret

    def _wait_for_crc_reply(self) -> MAVFTPReturn:
        """Wait for the matching CRC ACK or NAK after the request has been sent.

        Let the controller read the whole file even if the link is idle. Store
        the checksum on a valid ACK and return the decoded FTP result, a
        payload error on a malformed ACK, or a reply timeout at the deadline.
        """
        operation_name = "CalcFileCRC32"
        request = self.last_op
        reply_seq = (request.seq + 1) & 0xFFFF
        self.remote_crc32 = None
        deadline = perf_counter() + self.crc_timeout
        while (remaining := deadline - perf_counter()) > 0:
            message = self.master.recv_match(
                type="FILE_TRANSFER_PROTOCOL",
                blocking=True,
                timeout=min(remaining, 0.1),
            )
            if (
                message is None
                or message.get_srcSystem() != self.target_system
                or (self.target_component and message.get_srcComponent() != self.target_component)
                or message.target_system != self.master.source_system
                or message.target_component != self.master.source_component
            ):
                continue
            reply = self._MAVFTP__op_parse(message)
            if (
                reply.req_opcode != OP_CalcFileCRC32
                or reply.session != request.session
                or reply.seq != reply_seq
                or reply.opcode not in (OP_Ack, OP_Nack)
            ):
                continue
            if reply.opcode == OP_Ack:
                if reply.size != 4 or len(reply.payload) != 4:
                    return MAVFTPReturn(operation_name, FtpError.InvalidDataSize)
                self.remote_crc32 = struct.unpack("<I", reply.payload)[0]
            return self._MAVFTP__decode_ftp_ack_and_nack(reply)
        return MAVFTPReturn(operation_name, FtpError.RemoteReplyTimeout)


def download_file(
    remote_path: str,
    output: Path,
    connection: str = DEFAULT_CONNECTION,
    target_system: int | None = None,
    target_component: int | None = None,
    connection_timeout: float = DEFAULT_CONNECTION_TIMEOUT,
    transfer_timeout: float = DEFAULT_TRANSFER_TIMEOUT,
    burst_size: int = 80,
) -> None:
    """Download one remote file, verify its size, and report payload throughput.

    Args:
        remote_path: File path on the flight controller.
        output: Local destination, which must not already exist.
        connection: Pymavlink UDP or TCP connection string.
        target_system: Optional MAVLink system override; defaults to heartbeat source.
        target_component: Optional component override; defaults to heartbeat source.
        connection_timeout: Seconds to wait for the first heartbeat.
        transfer_timeout: Maximum seconds allowed by the MAVFTP receive loop.
        burst_size: Requested MAVFTP burst payload size in bytes.

    Returns:
        None after the verified file has been published.

    Raises:
        OSError, RuntimeError, TimeoutError, ValueError: On connection, transfer,
            validation, timeout, or local file errors.

    The output is first written under its destination directory and published
    only after MAVFTP reports completion and the byte count matches the remote
    file size. Connection or transfer errors raise an exception and leave no
    partial output file.
    """
    validate_remote_path(remote_path)
    if connection_timeout <= 0:
        raise ValueError("Connection timeout must be positive.")
    if transfer_timeout <= DEFAULT_IDLE_DETECTION_TIME:
        raise ValueError(
            f"Transfer timeout must exceed {DEFAULT_IDLE_DETECTION_TIME:g} seconds "
            "for pymavlink MAVFTP."
        )
    if not 1 <= burst_size <= MAX_BURST_SIZE:
        raise ValueError(f"Burst size must be between 1 and {MAX_BURST_SIZE} bytes.")

    destination = output.expanduser().absolute()
    if destination.exists():
        raise FileExistsError(f"Output already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    print(f"Connecting to {connection}...")
    master = mavutil.mavlink_connection(connection)
    try:
        heartbeat = master.wait_heartbeat(timeout=connection_timeout)
        if heartbeat is None:
            raise TimeoutError(f"No MAVLink heartbeat received within {connection_timeout:g} seconds.")

        selected_system = target_system if target_system is not None else heartbeat.get_srcSystem()
        selected_component = target_component if target_component is not None else heartbeat.get_srcComponent()
        master.target_system = selected_system
        master.target_component = selected_component
        print(f"Heartbeat from system {heartbeat.get_srcSystem()}, component {heartbeat.get_srcComponent()}")
        print(f"MAVFTP target: system {selected_system}, component {selected_component}")

        ftp = MAVFTP(
            master,
            target_system=selected_system,
            target_component=selected_component,
            settings=make_ftp_settings(burst_size),
        )

        with TemporaryDirectory(prefix=".mavftp-download-", dir=destination.parent) as temp_dir:
            temp_root = Path(temp_dir)
            staged_output = temp_root / "download.bin"
            ftp.temp_filename = str(temp_root / "download.part")
            transfer_started = perf_counter()
            completion_time: float | None = None
            previous_report_time = transfer_started
            previous_report_bytes = 0
            largest_read_retry_count = 0
            largest_duplicate_count = 0

            def report_progress(progress: float | None) -> None:
                """Display transfer-rate samples and mark full payload receipt.

                Args:
                    progress: MAVFTP's reported fraction, or ``None`` on failure/close.

                Returns:
                    None; updates the console and the enclosing transfer measurements.
                """
                nonlocal completion_time
                nonlocal previous_report_bytes
                nonlocal previous_report_time
                nonlocal largest_read_retry_count
                nonlocal largest_duplicate_count

                largest_read_retry_count = max(largest_read_retry_count, ftp.read_retries)
                largest_duplicate_count = max(largest_duplicate_count, ftp.duplicates)
                if progress is None or ftp.remote_file_size is None or ftp.remote_file_size <= 0:
                    return

                expected_bytes = ftp.remote_file_size
                received_bytes = min(ftp.read_total, expected_bytes)
                now = perf_counter()
                if now - previous_report_time >= 1 or received_bytes >= expected_bytes:
                    interval = max(now - previous_report_time, 1e-9)
                    speed_kbit = (received_bytes - previous_report_bytes) * 8 / interval / 1000
                    print(
                        f"\r{received_bytes / expected_bytes:6.1%}  {speed_kbit:7.1f} kbit/s",
                        end="",
                        flush=True,
                    )
                    previous_report_time = now
                    previous_report_bytes = received_bytes

                # This matches MAVFTP's completion condition for a known-size file.
                # The final protocol reply may still need an EOF probe for exact burst multiples.
                if ftp.read_total >= ftp.requested_size and not ftp.read_gaps and completion_time is None:
                    completion_time = now

            start_result = ftp.cmd_get([remote_path, str(staged_output)], progress_callback=report_progress)
            if start_result.error_code != FtpError.Success:
                raise RuntimeError(f"Could not start MAVFTP download (error {start_result.error_code}).")

            transfer_result = ftp.process_ftp_reply("Get", timeout=transfer_timeout)
            largest_read_retry_count = max(largest_read_retry_count, ftp.read_retries)
            largest_duplicate_count = max(largest_duplicate_count, ftp.duplicates)
            if transfer_result.error_code == FtpError.RemoteReplyTimeout:
                raise TimeoutError(f"MAVFTP download exceeded {transfer_timeout:g} seconds.")
            if not ftp.done or ftp.get_result is None:
                raise RuntimeError(
                    f"MAVFTP did not complete the download (error {transfer_result.error_code})."
                )

            expected_size = ftp.remote_file_size
            if expected_size is None:
                raise RuntimeError("The flight controller did not report the remote file size.")
            downloaded_size = staged_output.stat().st_size
            if downloaded_size != expected_size:
                raise OSError(
                    f"Download size mismatch: received {downloaded_size:,} of {expected_size:,} bytes."
                )

            if expected_size == 0:
                elapsed = 0.0
            elif completion_time is not None:
                elapsed = max(completion_time - transfer_started, 1e-9)
            else:
                # The pymavlink transfer loop returns after its configured idle drain.
                elapsed = max(
                    perf_counter() - transfer_started - ftp.ftp_settings.idle_detection_time,
                    1e-9,
                )

            destination.open("xb").close()
            try:
                staged_output.replace(destination)
            except OSError:
                destination.unlink()
                raise

    finally:
        master.close()

    print(f"\nDownloaded {downloaded_size:,} bytes to {destination}")
    if downloaded_size:
        print(f"MAVFTP payload time: {elapsed:.2f} s")
        print(f"Average file throughput: {downloaded_size * 8 / elapsed / 1000:.1f} kbit/s")
    else:
        print("The remote file is empty; throughput is not applicable.")
    print(f"MAVFTP read retries: {largest_read_retry_count}; duplicate chunks: {largest_duplicate_count}")


def upload_file(
    local_file: Path,
    remote_path: str,
    connection: str = DEFAULT_CONNECTION,
    target_system: int | None = None,
    target_component: int | None = None,
    connection_timeout: float = DEFAULT_CONNECTION_TIMEOUT,
    transfer_timeout: float = DEFAULT_TRANSFER_TIMEOUT,
    write_size: int = 80,
) -> None:
    """Upload a local file with MAVFTP and report acknowledged-byte throughput.

    Args:
        local_file: Existing local file to send.
        remote_path: Destination path on the flight controller; it must fit the
            MAVFTP ASCII path field, its parent directory must already exist,
            and the destination may need to be a new filename.
        connection: Pymavlink UDP or TCP connection string.
        target_system: Optional MAVLink system override; defaults to heartbeat source.
        target_component: Optional component override; defaults to heartbeat source.
        connection_timeout: Seconds to wait for the first heartbeat.
        transfer_timeout: Maximum seconds allowed by the MAVFTP receive loop.
        write_size: MAVFTP upload payload size, from 1 through 239 bytes.

    Returns:
        None after MAVFTP acknowledges all file blocks and the remote CRC32
        matches the local file CRC32.

    Raises:
        OSError, RuntimeError, TimeoutError, ValueError: On local file,
            connection, transfer, validation, or timeout errors. The remote
            controller may retain a partial file if an upload fails.

    The upload starts with one packet in flight, then adjusts the window using
    smoothed txbuf readings. The speed line displays the current window. After
    all blocks are acknowledged, the remote MAVFTP CRC32 is compared with the
    local file. The server must support ``CalcFileCRC32`` for validation.
    """
    validate_remote_path(remote_path)
    if connection_timeout <= 0:
        raise ValueError("Connection timeout must be positive.")
    if transfer_timeout <= DEFAULT_IDLE_DETECTION_TIME:
        raise ValueError(
            f"Transfer timeout must exceed {DEFAULT_IDLE_DETECTION_TIME:g} seconds "
            "for pymavlink MAVFTP."
        )
    if not 1 <= write_size <= MAX_BURST_SIZE:
        raise ValueError(f"Write size must be between 1 and {MAX_BURST_SIZE} bytes.")

    source_path = local_file.expanduser().absolute()
    if not source_path.is_file():
        raise FileNotFoundError(f"Local upload file does not exist or is not a file: {source_path}")
    file_size = source_path.stat().st_size

    print(f"Connecting to {connection}...")
    master = mavutil.mavlink_connection(connection)
    progress_width = 0
    try:
        heartbeat = master.wait_heartbeat(timeout=connection_timeout)
        if heartbeat is None:
            raise TimeoutError(f"No MAVLink heartbeat received within {connection_timeout:g} seconds.")

        selected_system = target_system if target_system is not None else heartbeat.get_srcSystem()
        selected_component = target_component if target_component is not None else heartbeat.get_srcComponent()
        master.target_system = selected_system
        master.target_component = selected_component
        print(f"Heartbeat from system {heartbeat.get_srcSystem()}, component {heartbeat.get_srcComponent()}")
        print(f"MAVFTP target: system {selected_system}, component {selected_component}")
        print(f"Uploading {file_size:,} bytes from {source_path} to {remote_path}")

        ftp = TxBufferMAVFTP(
            master,
            target_system=selected_system,
            target_component=selected_component,
            settings=make_ftp_settings(burst_size=80, write_size=write_size),
            max_in_flight=MAX_IN_FLIGHT_PACKETS,
            crc_timeout=transfer_timeout,
        )
        transfer_started = perf_counter()
        completion_time: float | None = None
        previous_report_time = transfer_started
        previous_report_bytes = 0

        def report_progress(progress: float | None) -> None:
            """Display upload speed and window status on one line and record completion.

            Args:
                progress: MAVFTP's acknowledged fraction, or ``None`` on failure/close.

            Returns:
                None; updates the console and enclosing transfer measurements.
            """
            nonlocal completion_time
            nonlocal previous_report_bytes
            nonlocal previous_report_time
            nonlocal progress_width

            if progress is None:
                return
            bounded_progress = min(max(progress, 0.0), 1.0)
            acknowledged_bytes = int(file_size * bounded_progress)
            now = perf_counter()
            if now - previous_report_time >= 1 or bounded_progress >= 1.0:
                interval = max(now - previous_report_time, 1e-9)
                speed_kbit = (acknowledged_bytes - previous_report_bytes) * 8 / interval / 1000
                if file_size:
                    line = (
                        f"{bounded_progress:6.1%}  {speed_kbit:7.1f} kbit/s - "
                        f"{ftp.upload_window_status()}"
                    )
                    print(f"\r{line.ljust(progress_width)}", end="", flush=True)
                    progress_width = len(line)
                previous_report_time = now
                previous_report_bytes = acknowledged_bytes
            if bounded_progress >= 1.0 and completion_time is None:
                completion_time = now

        with source_path.open("rb") as source:
            start_result = ftp.cmd_put(
                [str(source_path), remote_path],
                fh=source,
                progress_callback=report_progress,
            )
            if start_result.error_code != FtpError.Success:
                raise RuntimeError(f"Could not start MAVFTP upload (error {start_result.error_code}).")

            transfer_result = ftp.process_ftp_reply("Put", timeout=transfer_timeout)
            if transfer_result.error_code == FtpError.RemoteReplyTimeout:
                raise TimeoutError(f"MAVFTP upload exceeded {transfer_timeout:g} seconds.")
            if transfer_result.error_code != FtpError.Success:
                try:
                    error_name = FtpError(transfer_result.error_code).name
                except ValueError:
                    error_name = "UnknownError"
                message = (
                    f"MAVFTP {transfer_result.operation_name} failed: "
                    f"{error_name} (error {transfer_result.error_code})"
                )
                if transfer_result.error_code == FtpError.FileNotFound:
                    message += "; verify the remote path and that its parent directory exists"
                raise RuntimeError(message)
            if completion_time is None:
                raise RuntimeError(
                    "MAVFTP returned success without acknowledging all upload blocks."
                )

            local_crc32 = calculate_local_crc32(source_path)
            if progress_width:
                print(flush=True)
                progress_width = 0
            print("Verifying remote CRC32...", flush=True)
            crc_result = ftp.cmd_crc([remote_path])
            if crc_result.error_code == FtpError.RemoteReplyTimeout:
                raise TimeoutError(
                    f"No MAVFTP CalcFileCRC32 reply within {transfer_timeout:g} seconds."
                )
            if crc_result.error_code != FtpError.Success:
                try:
                    crc_error_name = FtpError(crc_result.error_code).name
                except ValueError:
                    crc_error_name = "UnknownError"
                filesystem_error = (
                    f", remote filesystem errno {crc_result.system_error}"
                    if crc_result.error_code == FtpError.FailErrno
                    else ""
                )
                raise RuntimeError(
                    f"MAVFTP remote CRC32 request failed: {crc_error_name} "
                    f"(error {crc_result.error_code}{filesystem_error})."
                )
            if ftp.remote_crc32 is None:
                raise RuntimeError(
                    "MAVFTP remote CRC32 request succeeded without returning a 32-bit CRC."
                )
            if ftp.remote_crc32 != local_crc32:
                raise RuntimeError(
                    "Uploaded file CRC32 mismatch: "
                    f"local=0x{local_crc32:08x}, remote=0x{ftp.remote_crc32:08x}."
                )

    finally:
        if progress_width:
            print(flush=True)
        master.close()

    elapsed = max(completion_time - transfer_started, 1e-9)
    print(f"Uploaded {file_size:,} bytes to {remote_path}")
    print(f"CRC32 verified: 0x{local_crc32:08x}")
    if file_size:
        print(f"MAVFTP acknowledged transfer time: {elapsed:.2f} s")
        print(f"Average file throughput: {file_size * 8 / elapsed / 1000:.1f} kbit/s")
    else:
        print("The local file is empty; throughput is not applicable.")


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for download/upload and UDP/TCP examples.

    Returns:
        Parser containing file paths, transfer mode, connection, and tuning options.
    """
    parser = argparse.ArgumentParser(
        description="Download or upload a flight-controller file over MAVFTP and benchmark throughput.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python example_esp32_download_file_MAVFTP.py /APM/LOGS/00000001.BIN "
            "--connection udpin:0.0.0.0:14550\n"
            "  python example_esp32_download_file_MAVFTP.py /APM/LOGS/00000001.BIN "
            "--connection tcp:192.168.1.105:5760 --output benchmark.bin"
            "\n"
            "  python example_esp32_download_file_MAVFTP.py /logs/benchmark.bin "
            "--upload-from benchmark.bin --connection udpin:0.0.0.0:14550\n"
            "  python example_esp32_download_file_MAVFTP.py /logs/benchmark.bin "
            "--upload-from benchmark.bin --connection tcp:192.168.1.105:5760"
        ),
    )
    parser.add_argument("remote_path", help="Flight-controller file path (source for download, destination for upload)")
    parser.add_argument("--upload-from", type=Path, metavar="LOCAL_FILE",
                        help="Upload this local file to remote_path instead of downloading")
    parser.add_argument("--connection", default=DEFAULT_CONNECTION,
                        help="pymavlink endpoint, such as udpin:0.0.0.0:14550 or tcp:192.168.1.105:5760")
    parser.add_argument("--output", type=Path, help="Local output file (default: remote filename in current folder)")
    parser.add_argument("--target-system", type=int, help="Target system ID (default: system that sent the heartbeat)")
    parser.add_argument("--target-component", type=int,
                        help="Target component ID (default: component that sent the heartbeat)")
    parser.add_argument("--connection-timeout", type=float, default=DEFAULT_CONNECTION_TIMEOUT, metavar="SECONDS",
                        help="Maximum time to wait for a MAVLink heartbeat")
    parser.add_argument("--transfer-timeout", type=float, default=DEFAULT_TRANSFER_TIMEOUT, metavar="SECONDS",
                        help="Time limit per transfer or remote CRC check (default: %(default)s), above 3.7 seconds")
    parser.add_argument("--burst-size", type=int, default=80, metavar="BYTES",
                        help=f"Requested MAVFTP download burst size (1-{MAX_BURST_SIZE})")
    parser.add_argument("--write-size", type=int, default=80, metavar="BYTES",
                        help=f"MAVFTP upload block size (1-{MAX_BURST_SIZE})")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse options and run the selected MAVFTP transfer.

    Args:
        argv: Optional argument sequence for embedding or command-line testing.

    Returns:
        Zero after success, one after a transfer failure, or 130 after interruption.

    Invalid command-line values are rejected by argparse with a usage message.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    for option_name, value, minimum, maximum in (
        ("--target-system", args.target_system, 1, 255),
        ("--target-component", args.target_component, 0, 255),
    ):
        if value is not None and not minimum <= value <= maximum:
            parser.error(f"{option_name} must be between {minimum} and {maximum}")
    if args.connection_timeout <= 0:
        parser.error("--connection-timeout must be positive")
    if args.transfer_timeout <= DEFAULT_IDLE_DETECTION_TIME:
        parser.error(f"--transfer-timeout must exceed {DEFAULT_IDLE_DETECTION_TIME:g} seconds")
    if not 1 <= args.burst_size <= MAX_BURST_SIZE:
        parser.error(f"--burst-size must be between 1 and {MAX_BURST_SIZE}")
    if not 1 <= args.write_size <= MAX_BURST_SIZE:
        parser.error(f"--write-size must be between 1 and {MAX_BURST_SIZE}")
    if args.upload_from is not None and args.output is not None:
        parser.error("--output applies only to downloads; omit it when using --upload-from")

    try:
        if args.upload_from is not None:
            upload_file(
                local_file=args.upload_from,
                remote_path=args.remote_path,
                connection=args.connection,
                target_system=args.target_system,
                target_component=args.target_component,
                connection_timeout=args.connection_timeout,
                transfer_timeout=args.transfer_timeout,
                write_size=args.write_size,
            )
        else:
            output = args.output or Path(PurePosixPath(args.remote_path).name or "download.bin")
            download_file(
                remote_path=args.remote_path,
                output=output,
                connection=args.connection,
                target_system=args.target_system,
                target_component=args.target_component,
                connection_timeout=args.connection_timeout,
                transfer_timeout=args.transfer_timeout,
                burst_size=args.burst_size,
            )
    except KeyboardInterrupt:
        print("\nTransfer stopped by user.")
        return 130
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        print(f"MAVFTP transfer failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
