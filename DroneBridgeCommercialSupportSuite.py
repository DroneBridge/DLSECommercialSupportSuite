# MIT License
#
# Copyright (c) 2026 Wolfgang Christl & foremost systems UG (haftungsbeschränkt)
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
import base64
import csv
import importlib.util
import os
import ipaddress
import struct
import subprocess
import sys
import tempfile
import socket
import select
import time
import re
import shutil
import zipfile
import esptool
import requests

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Set, Dict, Any, Optional, Tuple, Callable, BinaryIO
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from pymavlink import mavutil
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives import serialization
from cryptography.exceptions import InvalidSignature
from datetime import datetime
from urllib.parse import urljoin
from enum import Enum
from tqdm import tqdm
from pathlib import Path
from threading import Event
from dlse_cli_utils import resolve_resource_path
from nvs_partition_tool.nvs_parser import NVS_Partition

# Parameters for the request session using the web/REST:API of DLSE
MAX_RETRIES = 3
BACKOFF_FACTOR = 2.0
REQUEST_TIMEOUT = 5

DLSE_LICENSE_SERVER_BASE_URL = "https://drone-bridge.com"
DLSE_LICENSE_GENERATE_PATH = "/api/license/generate"
DLSE_RELEASES_PATH = "/api/dlse/releases"

DLSE_LICENSE_FOLDER = "received_licenses/" # Location of all received license files (excluding the EVALUATION licenses). Stored locally here.
DLSE_RELEASES_FOLDER = "dlse_releases"

DLSE_SETTINGS_PARTITION_ADDRESS = 0x9000 # Do not change
DLSE_SETTINGS_PARTITION_SIZE = 0x6000 # Do not change

class DBLogger:
    """
    Singleton logger class for DroneBridge operations.
    Ensures all logging from both user script and library functions goes to the same log file.
    """
    _instance = None
    _log_file = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def create_log_file(self, log_dir_path: str, log_file_prefix="dlse_flashing_log") -> str:
        """Set the log file path for this logger instance."""
        os.makedirs(log_dir_path, exist_ok=True)
        timestamp_file = datetime.now().strftime("%Y%m%d_%H%M%S")
        self._log_file = os.path.join(log_dir_path, f"{log_file_prefix}_{timestamp_file}.log")
        print(f"Created log file {self._log_file}")
        return self._log_file

    def log(self, message):
        """
        Log one timestamped message to the console and active UTF-8 log file.

        :param message: Value to convert to text and record.
        :return: None. Console encoding failures are replaced for display while
            the original Unicode message is retained in the log file.
        """
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        full_message = f"[{timestamp}] {message}"
        self._print_console(full_message)
        if self._log_file is None:
            self.create_log_file("logs")
        if self._log_file:
            try:
                with open(self._log_file, "a", encoding='utf-8') as f:
                    f.write(full_message + "\n")
            except Exception as e:
                self._print_console(f"Error writing to log file: {e}")
        else:
            self._print_console("Cannot log. No log file created by DBLogger")

    @staticmethod
    def _print_console(message: str) -> None:
        """
        Print text safely when the active Windows console lacks Unicode support.

        :param message: Unicode text intended for standard output.
        :return: None. Unsupported characters are replaced only in console
            output; callers retain the original text for file logging.
        """
        try:
            print(message)
        except UnicodeEncodeError:
            encoding = getattr(sys.stdout, "encoding", None) or "ascii"
            safe_message = message.encode(encoding, errors="replace").decode(encoding)
            print(safe_message)


class DBLicenseType(Enum):
    TRIAL = 0
    EVALUATION = 1
    ACTIVATED = 2
    EXPIRED = 3


class DBLicenseActivationStatus(Enum):
    """Machine-readable states for over-the-air DLSE license activation."""
    ACTIVATED = "activated"
    ALREADY_ACTIVATED = "already_activated"
    SKIPPED_DUPLICATE = "skipped_duplicate"
    FAILED = "failed"


@dataclass
class DBLicenseActivationResult:
    """Structured result returned after attempting OTA license activation."""
    device_ip: str
    success: bool
    status: DBLicenseActivationStatus
    message: str
    activation_key: str | None = None
    license_path: str | None = None
    sys_id: int | None = None


@dataclass
class DBDLSERelease:
    """DLSE firmware release metadata returned by the DroneBridge license server."""
    release_date: str
    name: str
    download_link: str

    @property
    def safe_folder_name(self) -> str:
        """
        Build a filesystem-safe folder name for caching this release.

        :return: Path-safe folder name containing the release date and name.
        """
        label = f"{self.release_date}_{self.name}".strip("_")
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("._") or "dlse_release"


@dataclass
class DBApiOperationResult:
    """Structured result for a REST operation that does not return device data."""
    success: bool
    message: str
    status_code: int | None = None
    response: dict[str, Any] | None = None


class DBOtaStage(Enum):
    """Stages emitted by the callback-driven OTA update workflow."""
    VALIDATING = "validating"
    INSPECTING = "inspecting"
    UPLOADING_WWW = "uploading_www"
    WAITING = "waiting"
    UPLOADING_FIRMWARE = "uploading_firmware"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass
class DBOtaProgress:
    """Progress notification emitted while updating one ESP32."""
    device_ip: str
    stage: DBOtaStage
    sent_bytes: int = 0
    total_bytes: int = 0
    message: str = ""


@dataclass
class DBOtaUpdateResult:
    """Structured result returned by :func:`db_api_ota_update_device`."""
    device_ip: str
    success: bool
    stage: DBOtaStage
    message: str
    chip_id: int | None = None
    www_path: str | None = None
    firmware_path: str | None = None

class DLSESupportedChips(Enum):
    ESP32C3 = 5
    ESP32C5 = 23
    ESP32C6 = 13

def is_valid_supported_dlse_chip(value: int):
    """
    Check if the provided value represents a valid and supported DSLE Chip ID
    :param value: Chip ID to check for DLSE support
    :return: True if supported, False otherwise
    """
    try:
        DLSESupportedChips(value)
        return True
    except ValueError:
        return False

def db_get_dlse_lic_from_local_storage(activation_key: str, local_lic_folder=DLSE_LICENSE_FOLDER) -> str | None:
    """
    If we already have the license offline in the DLSE_LICENSE_FOLDER we can get it from there.
    Returns the path to the extracted license file or None if an error occurs.
    """
    logger = DBLogger()

    if not os.path.exists(local_lic_folder):
        logger.log(f"❌ License folder '{local_lic_folder}' does not exist.")
        return None

    # Construct the expected license filename
    # Escape path unsafe character "/" with "_"
    safe_filename = activation_key.replace("/", "_")
    license_filename = f"{safe_filename}.dlselic"
    license_file_path = os.path.join(local_lic_folder, license_filename)

    if not os.path.exists(license_file_path):
        logger.log(f"❌ License file not found in local storage: {license_file_path}")
        return None

    # Validate the license
    is_valid, license_info = db_dlse_validate_license(license_file_path, match_activation_key=activation_key)
    if not is_valid:
        logger.log(f"❌ License file found in local storage, but it is invalid: {license_file_path}")
        return None

    logger.log(f"✅ Found valid license in local storage: {license_file_path}")
    return license_file_path


def db_build_dlse_license_generate_url(base_url: str = DLSE_LICENSE_SERVER_BASE_URL) -> str:
    """
    Build the DLSE license generation endpoint from a configurable server base URL.

    :param base_url: License server base URL such as ``https://drone-bridge.com``.
        Passing the full ``/api/license/generate`` endpoint is also accepted for
        backwards compatibility.
    :return: Full URL for the license generation API endpoint.
    """
    clean_base_url = (base_url or DLSE_LICENSE_SERVER_BASE_URL).strip()
    if clean_base_url.rstrip("/").endswith(DLSE_LICENSE_GENERATE_PATH):
        return clean_base_url.rstrip("/")
    return urljoin(f"{clean_base_url.rstrip('/')}/", DLSE_LICENSE_GENERATE_PATH.lstrip("/"))


def db_build_dlse_releases_url(base_url: str = DLSE_LICENSE_SERVER_BASE_URL) -> str:
    """
    Build the DLSE releases endpoint from a configurable license server base URL.

    :param base_url: License server base URL such as ``https://drone-bridge.com``.
        Passing the full ``/api/dlse/releases`` endpoint is also accepted.
    :return: Full URL for the DLSE releases API endpoint.
    """
    clean_base_url = (base_url or DLSE_LICENSE_SERVER_BASE_URL).strip()
    if clean_base_url.rstrip("/").endswith(DLSE_RELEASES_PATH):
        return clean_base_url.rstrip("/")
    return urljoin(f"{clean_base_url.rstrip('/')}/", DLSE_RELEASES_PATH.lstrip("/"))


def db_is_dlse_lic_server_available(lic_server_address: str = DLSE_LICENSE_SERVER_BASE_URL) -> bool:
    """
    Check whether the configured DLSE license server is reachable.

    :param lic_server_address: License server base URL. The default is
        ``DLSE_LICENSE_SERVER_BASE_URL``. A full ``/api/license/generate`` URL is
        accepted for compatibility with existing callers.
    :return: ``True`` when the server responds with a non-5xx status, otherwise
        ``False`` for server errors or request failures. An unavailable log file
        does not change the result of the check.
    """
    logger = DBLogger()
    lic_server_address = db_build_dlse_license_generate_url(lic_server_address)
    try:
        response = requests.get(lic_server_address, timeout=5)
        if response.status_code < 500:
            try:
                logger.log("✅ License server is reachable")
            except OSError:
                pass
            return True
        else:
            try:
                logger.log(f"❌ License server returned status code: {response.status_code}")
            except OSError:
                pass
            return False
    except requests.RequestException as e:
        try:
            logger.log(f"❌ License server not available: {e}")
        except OSError:
            pass
        return False

def db_api_get_dlse_releases(token: str, base_url: str = DLSE_LICENSE_SERVER_BASE_URL) -> list[DBDLSERelease] | None:
    """
    Fetch the DLSE firmware releases available to the authenticated user.

    :param token: Bearer token for the DroneBridge license server.
    :param base_url: License server base URL. A full ``/api/dlse/releases`` URL
        is accepted for tests or custom deployments.
    :return: List of release metadata objects, or ``None`` if authentication,
        request, response validation, or JSON parsing fails.
    """
    logger = DBLogger()
    if not token or not token.strip():
        logger.log("Missing DroneBridge activation token for release listing.")
        return None

    releases_url = db_build_dlse_releases_url(base_url)
    headers = {
        "Authorization": f"Bearer {token.strip()}",
        "Accept": "application/json",
    }
    max_attempts = 3
    connect_timeout_s = 5
    read_timeout_s = 30

    for attempt in range(1, max_attempts + 1):
        try:
            logger.log(f"Requesting available DLSE releases from {releases_url}... (attempt {attempt}/{max_attempts})")
            response = requests.get(
                releases_url,
                headers=headers,
                timeout=(connect_timeout_s, read_timeout_s),
            )
            status = response.status_code

            if status == 200:
                try:
                    payload = response.json()
                except ValueError as e:
                    logger.log(f"Release listing returned malformed JSON: {e}")
                    return None

                if not isinstance(payload, dict) or payload.get("ok") is not True:
                    logger.log("Release listing request was rejected by the server.")
                    return None

                raw_releases = payload.get("releases")
                if not isinstance(raw_releases, list):
                    logger.log("Release listing response is missing the releases list.")
                    return None

                releases: list[DBDLSERelease] = []
                for idx, raw_release in enumerate(raw_releases, start=1):
                    if not isinstance(raw_release, dict):
                        logger.log(f"Release entry {idx} is malformed.")
                        return None
                    release_date = raw_release.get("release_date")
                    name = raw_release.get("name")
                    download_link = raw_release.get("download_link")
                    if not all(isinstance(value, str) and value.strip() for value in (release_date, name, download_link)):
                        logger.log(f"Release entry {idx} is missing release_date, name, or download_link.")
                        return None
                    releases.append(DBDLSERelease(
                        release_date=release_date.strip(),
                        name=name.strip(),
                        download_link=download_link.strip(),
                    ))

                logger.log(f"Found {len(releases)} DLSE release(s) available for this account.")
                return releases

            try:
                resp_text = response.text
                if resp_text and len(resp_text) > 2000:
                    resp_text = resp_text[:2000] + "...<truncated>"
            except Exception:
                resp_text = "<unavailable>"

            logger.log(f"Failed to list DLSE releases. Status Code: {status}")
            logger.log(f"Response: {resp_text}")
            if status not in (429, 500, 502, 503, 504):
                return None

        except (requests.Timeout, requests.ConnectionError, requests.RequestException) as e:
            logger.log(f"Request error while listing DLSE releases: {e}")
        except Exception as e:
            logger.log(f"Error while listing DLSE releases: {e}")

        if attempt < max_attempts:
            time.sleep(1.0 * attempt)

    return None


def db_list_offline_dlse_releases(releases_dir: str | Path = DLSE_RELEASES_FOLDER) -> list[str]:
    """
    List locally cached DLSE release folders that contain the required binaries.

    :param releases_dir: Directory containing extracted DLSE release folders.
    :return: Valid release root folder paths. Invalid or incomplete folders are skipped.
    """
    logger = DBLogger()
    releases_path = Path(releases_dir)
    if not releases_path.exists():
        logger.log(f"DLSE releases folder '{releases_path}' does not exist yet.")
        return []
    if not releases_path.is_dir():
        logger.log(f"DLSE releases path '{releases_path}' is not a folder.")
        return []

    offline_releases: list[str] = []
    for candidate in sorted(releases_path.iterdir()):
        if not candidate.is_dir():
            continue
        release_root = db_find_extracted_dlse_release_root(candidate)
        if release_root is not None:
            offline_releases.append(str(release_root))
    return offline_releases


def db_has_release_binaries_quiet(release_path: str | Path) -> bool:
    """
    Check whether a folder looks like a valid DLSE release root without logging.

    This is used while probing extracted archive layouts where invalid candidate
    folders are expected and should not produce operator-facing error messages.

    :param release_path: Candidate DLSE release root folder.
    :return: ``True`` when the required settings file and chip flash argument
        files are present, otherwise ``False``.
    """
    release_root = Path(release_path)
    if not release_root.exists() or not release_root.is_dir():
        return False
    if not (release_root / "db_show_params.csv").exists():
        return False

    for chip in DLSESupportedChips:
        bin_folder = db_get_bin_folder(chip.value)
        if bin_folder == 0:
            continue
        if not (release_root / bin_folder / "flash_args.txt").exists():
            return False
    return True


def db_find_extracted_dlse_release_root(extract_dir: str | Path) -> Path | None:
    """
    Find the valid DLSE release root in an extracted archive directory.

    :param extract_dir: Directory where a release zip was extracted.
    :return: Path to the release root folder, or ``None`` when required binaries
        are missing.
    """
    extract_path = Path(extract_dir)
    if db_has_release_binaries_quiet(extract_path):
        return extract_path

    child_dirs = [child for child in extract_path.iterdir() if child.is_dir()]
    if len(child_dirs) == 1 and db_has_release_binaries_quiet(child_dirs[0]):
        return child_dirs[0]

    for child in child_dirs:
        if db_has_release_binaries_quiet(child):
            return child
    return None


def db_download_and_extract_dlse_release(
        release: DBDLSERelease | str,
        token: str,
        output_dir: str | Path = DLSE_RELEASES_FOLDER,
        base_url: str = DLSE_LICENSE_SERVER_BASE_URL) -> str | None:
    """
    Download a DLSE release zip, extract it into the local release cache, and delete the zip.

    Existing extracted files in the target release folder are overwritten by
    deleting and recreating that folder before extraction. The downloaded zip is
    removed only after a successful extraction and binary validation.

    :param release: Release metadata returned by ``db_api_get_dlse_releases`` or
        a direct download link.
    :param token: Bearer token for the DroneBridge license server.
    :param output_dir: Parent directory used for cached release folders.
    :param base_url: License server base URL used to resolve relative downloads.
    :return: Path to the extracted release root folder, or ``None`` on download,
        extraction, validation, or filesystem failure.
    """
    logger = DBLogger()
    if not token or not token.strip():
        logger.log("Missing DroneBridge activation token for release download.")
        return None

    if isinstance(release, DBDLSERelease):
        download_link = release.download_link
        folder_name = release.safe_folder_name
    else:
        download_link = str(release or "").strip()
        archive_stem = Path(download_link.split("?", 1)[0]).stem
        folder_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", archive_stem).strip("._") or "dlse_release"

    if not download_link:
        logger.log("Missing DLSE release download link.")
        return None

    download_url = urljoin(f"{base_url.rstrip('/')}/", download_link)
    output_path = Path(output_dir)
    extract_path = output_path / folder_name
    zip_path = output_path / f"{folder_name}.zip"
    headers = {"Authorization": f"Bearer {token.strip()}"}
    max_attempts = 3
    connect_timeout_s = 5
    read_timeout_s = 120

    try:
        output_path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.log(f"Could not create release output folder '{output_path}': {e}")
        return None

    for attempt in range(1, max_attempts + 1):
        bytes_written = 0
        try:
            logger.log(f"Downloading DLSE release from {download_url}... (attempt {attempt}/{max_attempts})")
            response = requests.get(
                download_url,
                headers=headers,
                stream=True,
                timeout=(connect_timeout_s, read_timeout_s),
            )
            status = response.status_code
            if status == 200:
                with open(zip_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        bytes_written += len(chunk)
                response.close()

                if bytes_written <= 0:
                    logger.log("Release download returned 200 but contained no data.")
                    try:
                        zip_path.unlink()
                    except OSError:
                        pass
                else:
                    break
            else:
                try:
                    resp_text = response.text
                    if resp_text and len(resp_text) > 2000:
                        resp_text = resp_text[:2000] + "...<truncated>"
                except Exception:
                    resp_text = "<unavailable>"
                finally:
                    try:
                        response.close()
                    except Exception:
                        pass

                logger.log(f"Failed to download DLSE release. Status Code: {status}")
                logger.log(f"Response: {resp_text}")
                if status not in (429, 500, 502, 503, 504):
                    return None

        except (requests.Timeout, requests.ConnectionError, requests.RequestException) as e:
            logger.log(f"Request error while downloading DLSE release: {e}")
        except OSError as e:
            logger.log(f"File error while saving DLSE release: {e}")
            return None
        except Exception as e:
            logger.log(f"Error while downloading DLSE release: {e}")

        if attempt < max_attempts:
            time.sleep(1.0 * attempt)
    else:
        return None

    try:
        if not zipfile.is_zipfile(zip_path):
            logger.log(f"Downloaded release file is not a valid zip archive: {zip_path}")
            return None

        if extract_path.exists():
            if not extract_path.is_dir():
                logger.log(f"Extraction target exists but is not a folder: {extract_path}")
                return None
            shutil.rmtree(extract_path)
        extract_path.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(zip_path, "r") as archive:
            resolved_extract_path = extract_path.resolve()
            for member in archive.infolist():
                member_target = (extract_path / member.filename).resolve()
                try:
                    member_target.relative_to(resolved_extract_path)
                except ValueError:
                    logger.log(f"Refusing to extract unsafe zip member: {member.filename}")
                    return None
            archive.extractall(extract_path)

        release_root = db_find_extracted_dlse_release_root(extract_path)
        if release_root is None:
            logger.log(f"Extracted release does not contain the required DLSE binaries: {extract_path}")
            return None

        zip_path.unlink()
        logger.log(f"DLSE release extracted to '{release_root}'")
        return str(release_root)

    except (OSError, zipfile.BadZipFile) as e:
        logger.log(f"Error while extracting DLSE release: {e}")
        return None


def db_get_bin_folder(_chip_id: int):
    logger = DBLogger()
    # Folder names in the release binaries
    DLSEBinFolderNames = {"C3_folder": "esp32c3_generic", "C5_folder": "esp32c5_generic",
                          "C6_folder": "esp32c6_generic"}
    if _chip_id == 5:
        return DLSEBinFolderNames["C3_folder"]
    elif _chip_id == 13:
        return DLSEBinFolderNames["C6_folder"]
    elif _chip_id == 23:
        return DLSEBinFolderNames["C5_folder"]
    else:
        logger.log("db_get_bin_folder: error, unsupported chip id!")
        return 0

def db_check_release_binaries_present(_dlse_release_path: str) -> bool:
    """
    Checks if the DroneBridge release binaries are present for all supported chip types.
    Verifies that the necessary subfolders exist and contain the flash_args.txt file.

    :param _dlse_release_path: Path to the DLSE release root directory
    :return: True if all required binaries are present, False otherwise
    """
    logger = DBLogger()
    if not os.path.exists(_dlse_release_path):
        logger.log(f"❌ Release path '{_dlse_release_path}' does not exist.")
        return False

    # Check for db_show_params.csv in the release root
    params_csv = os.path.join(_dlse_release_path, "db_show_params.csv")
    if not os.path.exists(params_csv):
        logger.log(f"❌ Missing db_show_params.csv in release folder '{_dlse_release_path}'.")
        return False

    # Check all supported chip folders
    all_folders_present = True
    for chip in DLSESupportedChips:
        bin_folder = db_get_bin_folder(chip.value)
        if bin_folder == 0:
            continue

        bin_folder_path = os.path.join(_dlse_release_path, bin_folder)
        flash_args_path = os.path.join(bin_folder_path, "flash_args.txt")

        if not os.path.exists(bin_folder_path):
            logger.log(f"❌ Missing binary folder for {chip.name}: '{bin_folder_path}'")
            all_folders_present = False
        elif not os.path.exists(flash_args_path):
            logger.log(f"❌ Missing flash_args.txt in '{bin_folder_path}'")
            all_folders_present = False
        else:
            logger.log(f"    Found binaries for {chip.name} in '{bin_folder_path}'")

    if all_folders_present:
        logger.log(f"  ✅ All required release binaries are present in '{_dlse_release_path}'")

    return all_folders_present


def db_get_dlse_lic_via_serial(_serial_port: str, _baud: int, _use_cmd_line_tool=False) -> str | None:
    """Downloads the settings partition from ESP32 and extracts the license file.
    Returns the path to the extracted license file or None if an error occurs."""
    logger = DBLogger()

    try:
        # Connect to the ESP32
        if not _use_cmd_line_tool:
            with esptool.detect_chip(_serial_port, baud=_baud) as esp:
                esp.connect()
                esp = esptool.run_stub(esp)  # Run the stub loader (optional)
                esptool.attach_flash(esp)  # Attach the flash memory chip, required for flash operations
                esptool.flash_id(esp)  # Print information about the flash chip
                logger.log(f"Connected to {_serial_port}...")
                # Read the settings partition from flash
                logger.log(f"Reading settings partition at address 0x{DLSE_SETTINGS_PARTITION_ADDRESS:x}...")
                partition_data = esptool.read_flash(esp, DLSE_SETTINGS_PARTITION_ADDRESS, DLSE_SETTINGS_PARTITION_SIZE, output=None)
        else:
            temp_settings_part_file = os.path.join(tempfile.gettempdir(), "read_settings_partition.bin")
            cmd = [
                sys.executable, "-m", "esptool",
                "--port", _serial_port,
                "--baud", str(_baud),
                "read-flash",
                str(DLSE_SETTINGS_PARTITION_ADDRESS),
                str(DLSE_SETTINGS_PARTITION_SIZE),
                temp_settings_part_file
            ]
            subprocess.check_output(cmd, shell=True, stderr=subprocess.STDOUT)
            partition_data = None
            with open(temp_settings_part_file, 'rb') as f:
                partition_data = f.read()
            os.remove(temp_settings_part_file)

        # Parse the NVS partition
        nvs_partition = NVS_Partition("settings", bytearray(partition_data))

        # Search for the license in namespace "license" with key "db_lic_key"
        license_data = None
        license_namespace_id = None

        # First, find the namespace ID for "license"
        for page in nvs_partition.pages:
            if page.is_empty:
                continue
            for entry in page.entries:
                if entry.state == "Written" and entry.metadata['type'] == 'uint8_t' and entry.key == "license":
                    license_namespace_id = entry.data['value']
                    break
            if license_namespace_id is not None:
                break

        if license_namespace_id is None:
            logger.log("❌ Error: Namespace 'license' not found in NVS partition. Maybe the ESP32 was not activated yet?")
            return None

        # Now find the blob with key "db_lic_key" in that namespace
        for page in nvs_partition.pages:
            if page.is_empty:
                continue
            for entry in page.entries:
                if (entry.state == "Written" and
                    entry.metadata['namespace'] == license_namespace_id and
                    entry.key == "db_lic_key" and
                    entry.metadata['type'] == 'blob_data'):

                    # Extract blob data from child entries
                    blob_data = bytearray()
                    for child in entry.children:
                        blob_data += child.raw

                    # Trim to actual size
                    if entry.data and 'size' in entry.data:
                        blob_data = blob_data[:entry.data['size']]

                    license_data = bytes(blob_data)
                    break
            if license_data is not None:
                break

        if license_data is None:
            logger.log("❌ Error: 'db_lic_key' not found in 'license' namespace")
            return None

        # Save the license file to a temporary location
        temp_dir = tempfile.gettempdir()
        license_file_path = os.path.join(temp_dir, "extracted_license.dlselic")

        with open(license_file_path, 'wb') as f:
            f.write(license_data)

        logger.log(f"✅ License extracted successfully to: {license_file_path}")
        if not db_dlse_validate_license(license_file_path):
            logger.log(f"❌ Error license is invalid: {license_file_path}")
            return None

        return license_file_path

    except Exception as e:
        logger.log(f"❌ Error extracting license: {e}")
        return None

def db_dlse_validate_license(license_file: str, match_activation_key=None) -> tuple[bool, dict | None]:
    """
    Verifies the signature of a license file using the public key.

    Supply match_activation_key as base64 encoded activation key to check if the license is valid for that specific activation key
    """
    def load_public_key(public_key_file="resources/pubkey_DLSE.pem"):
        """
        Load the public key from the source checkout or installed package resources.

        :param public_key_file: Source checkout or package-relative public key path.
        :return: Loaded public key object, or ``None`` when the key cannot be found.
        """
        try:
            resolved_public_key_file = resolve_resource_path(public_key_file)
            if resolved_public_key_file is None:
                print(f"❌ Public key not found at {public_key_file}")
                return None
            with open(resolved_public_key_file, "rb") as key_file:
                _public_key = serialization.load_pem_public_key(key_file.read())
        except FileNotFoundError:
            print(f"❌ Public key not found at {public_key_file}")
            return None
        return _public_key

    logger = DBLogger()
    logger.log("Validating license...")
    public_key = load_public_key()
    if not public_key:
        return False, None

    with open(license_file, "rb") as f:
        license_data = f.read()

    # The last 512 bytes are the signature, before that are 4 bytes for the license type
    # and 8 bytes for the timestamp. The rest is the activation key.
    activation_key_len = len(license_data) - 512 - 4 - 8
    if activation_key_len <= 0:
        logger.log("❌ Invalid license file format.")
        return False, None

    # Unpack the license data to get the signature and the data that was signed
    try:
        activation_key, license_type, valid_till_timestamp, signature = struct.unpack(
            f"<{activation_key_len}sIq512s", license_data
        )
    except struct.error:
        logger.log("❌ Could not unpack license data. The file may be corrupt.")
        return False, None

    # Reconstruct the original data that was signed
    data_to_verify = struct.pack(f"<{activation_key_len}sIq", activation_key, license_type, valid_till_timestamp)

    # Verify the signature
    try:
        public_key.verify(
            signature,
            data_to_verify,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.MAX_LENGTH
            ),
            hashes.SHA256()
        )
        logger.log("✅ License signature is valid.")
        license_info = {
            "activation_key_b64": base64.b64encode(activation_key).decode('utf-8'),
            "license_type": license_type,
            "valid_till": valid_till_timestamp,
            "data_to_verify": base64.b64encode(data_to_verify)
        }
        # Additional check if the license is assigned to the specified activation key if provided as a parameter
        if match_activation_key is not None:
            if base64.b64encode(activation_key).decode('utf-8') != match_activation_key:
                logger.log(f"❌ License verification failed since license is not assigned to the activation key {match_activation_key}")
                return False, license_info
            else:
                logger.log(f"✅ License matches activation key {match_activation_key}")

        return True, license_info
    except InvalidSignature:
        logger.log("❌ License signature is invalid.")
        return False, None
    except Exception as e:
        logger.log(f"❌ Error during verification of the DLSE license file: {e}")
        return False, None

def db_get_esp32_chip_id(_serial_port: str, _baud_rate: int, _use_cmd_line_tool=False) -> int | None:
    """
    Connects to the ESP32 and gets the chip ID (tells us if it is a C3, C5 or C6 module).
    Retries up to 4 times on failure.
    Returns None if an error occurs.
    If _use_cmd_line_tool is set, then the specified commandline esptool.py is used to detect the chip_id.
    This may be more robust in some cases but is generally not needed.
    """
    logger = DBLogger()
    max_retries = 4
    for attempt in range(max_retries):
        logger.log(f"Attempting to get chip ID ({attempt + 1}/{max_retries})...")
        try:
            if not _use_cmd_line_tool:
                esp = None
                try:
                    esp = esptool.detect_chip(_serial_port, baud=_baud_rate)
                    logger.log(f"Connected to {_serial_port}...")
                    chip_id = esp.get_chip_id()
                    if chip_id:
                        return chip_id
                    else:
                        raise Exception("esptool.detect_chip succeeded but get_chip_id() returned None")
                finally:
                    if esp is not None and hasattr(esp, '_port') and esp._port is not None and esp._port.is_open:
                        esp._port.close()
            else:
                # Use the specified commandline esptool.py to detect the chip id
                cmd = [
                    sys.executable, "-m", "esptool",
                    "--port", _serial_port,
                    "--baud", str(_baud_rate),
                    "chip-id",
                ]
                output = subprocess.check_output(cmd, shell=True, stderr=subprocess.STDOUT)
                output_str = output.decode('utf-8')
                if "ESP32-C3" in output_str:
                    return DLSESupportedChips.ESP32C3.value
                elif "ESP32-C5" in output_str:
                    return DLSESupportedChips.ESP32C5.value
                elif "ESP32-C6" in output_str:
                    return DLSESupportedChips.ESP32C6.value
                else:
                    raise Exception(f"Unknown Chip ID using command line tool: {output_str}")
        except Exception as e:
            logger.log(f"Attempt {attempt + 1}/{max_retries} failed: {e}")
            if attempt < max_retries - 1:
                time.sleep(1)  # Wait 1 second before retrying

    logger.log(f"Error: Could not get chip ID after {max_retries} attempts.")
    return None

def db_create_address_binary_map(_esp_chip_id: int, _dlse_release_path: str,
                                 _settings_partition_bin_path: str) -> dict | None:
    """Creates the address to binary map based on flash_args.txt file.
    Returns None if an error occurs."""
    logger = DBLogger()
    bin_folder = db_get_bin_folder(_esp_chip_id)
    flash_args_path = os.path.join(_dlse_release_path, bin_folder, "flash_args.txt")

    if not os.path.exists(flash_args_path):
        logger.log(f"Error: flash_args.txt not found at {flash_args_path}")
        return None

    address_binary_map = {}
    try:
        with open(flash_args_path, 'r') as f:
            content = f.read().strip()
            # Split by whitespace and parse address-file pairs
            parts = content.split()
            i = 0
            while i < len(parts):
                part = parts[i]
                # Check if this part is an address (starts with 0x)
                if part.startswith('0x'):
                    address = int(part, 16)
                    # Next part should be the binary file
                    if i + 1 < len(parts):
                        binary_file_path = parts[i + 1]
                        # Extract just the filename from the path
                        binary_filename = os.path.basename(binary_file_path)
                        address_binary_map[address] = os.path.join(_dlse_release_path, bin_folder, binary_filename)
                        i += 2
                    else:
                        i += 1
                else:
                    i += 1
        # Add settings partition at the end
        address_binary_map[DLSE_SETTINGS_PARTITION_ADDRESS] = _settings_partition_bin_path
        return address_binary_map
    except Exception as e:
        logger.log(f"Error parsing flash_args.txt: {e}")
        return None


def db_get_activation_key(_serial_port: str, _baud: int, _use_cmd_line_tool=False) -> str | None:
    """
    Connects to the ESP32 and calculates the activation key.
    Retries up to 4 times on failure.
    Returns None if an error occurs.
    """
    logger = DBLogger()
    max_retries = 4
    for attempt in range(max_retries):
        logger.log(f"Attempting to get activation key ({attempt + 1}/{max_retries})...")
        activation_key = None
        esp = None
        try:
            if not _use_cmd_line_tool:
                # Use the standard way with the embedded python library to detect the chip id
                # Connect to the ESP32
                esp = esptool.detect_chip(_serial_port, baud=_baud)
                logger.log(f"Connected to {_serial_port}...")

                # Read MAC Address
                mac = esp.read_mac()
                mac_str = ':'.join(map(lambda x: '{:02x}'.format(x), mac))
                logger.log(f"MAC Address: {mac_str}")

                # Calculate Activation Key
                chip_id = esp.get_chip_id()
                chip_rev = esp.get_chip_revision()
                chip_type = esp.get_chip_description()
                logger.log(f"Chip Type: {chip_type} ID: {chip_id} Rev: {chip_rev}")

                # Use little-endian (<)
                mac_bytes = bytes(mac)
                packed_data = struct.pack('<6sBH', mac_bytes, chip_id, chip_rev)
                activation_key = base64.b64encode(packed_data).decode('utf-8')
                return activation_key

            else:
                # Use the specified commandline esptool.py to detect chip info + BASE MAC
                cmd = [
                    sys.executable, "-m", "esptool",
                    "--port", _serial_port,
                    "--baud", str(_baud),
                    "read_mac",
                ]
                output = subprocess.check_output(cmd, shell=True, stderr=subprocess.STDOUT)
                output_str = output.decode("utf-8", errors="replace")

                chip_type = None
                chip_rev = None
                base_mac = None

                chip_type_match = re.search(r"Chip type:\s*(.+)", output_str)
                if chip_type_match:
                    chip_type = chip_type_match.group(1).strip()

                rev_match = re.search(r"revision\s+v?(\d+)(?:\.(\d+))?", output_str, re.IGNORECASE)
                if rev_match:
                    major = int(rev_match.group(1))
                    minor = int(rev_match.group(2) or 0)
                    chip_rev = major * 100 + minor

                base_mac_match = re.search(r"BASE MAC:\s*([0-9a-fA-F:]{17})", output_str)
                if base_mac_match:
                    base_mac = base_mac_match.group(1).lower()

                if "ESP32-C3" in output_str:
                    chip_id = DLSESupportedChips.ESP32C3.value
                elif "ESP32-C5" in output_str:
                    chip_id = DLSESupportedChips.ESP32C5.value
                elif "ESP32-C6" in output_str:
                    chip_id = DLSESupportedChips.ESP32C6.value
                else:
                    chip_id = None
                    logger.log("Unknown Chip ID using command line tool")

                logger.log(f"Chip Type: {chip_type} ID: {chip_id} Rev: {chip_rev} BASE MAC: {base_mac}")

                if chip_id is not None and chip_rev is not None and base_mac is not None:
                    mac_bytes = bytes.fromhex(base_mac.replace(":", ""))
                    packed_data = struct.pack("<6sBH", mac_bytes, chip_id, chip_rev)
                    activation_key = base64.b64encode(packed_data).decode("utf-8")
                    return activation_key
                else:
                    raise Exception("Could not derive activation key from esptool output (missing chip_id/chip_rev/base_mac).")

        except Exception as e:
            logger.log(f"Attempt {attempt + 1}/{max_retries} failed: {e}")
            if attempt < max_retries - 1:
                time.sleep(1)  # Wait 1 second before retrying
        finally:
            if esp is not None and hasattr(esp, '_port') and esp._port is not None and esp._port.is_open:
                esp._port.close()

    logger.log(f"Error: Could not get activation key after {max_retries} attempts.")
    return None


def db_embed_license_in_settings_csv(_settings_csv_file_path: str, _license_file_path: str,
                                     create_new_file=False) -> str | None:
    """
    Appends or updates the content of the license file in the settings CSV file.
    The license content is base64 encoded and added as a binary entry.
    Entry format: db_lic_key,data,base64,<BASE64_LICENSE_CONTENT>
    Ensures 'license,namespace,,' header exists if adding new key.
    """
    logger = DBLogger()
    if not os.path.exists(_settings_csv_file_path):
        logger.log(f"❌ Error: The file '{_settings_csv_file_path}' was not found.")
        return None

    if not os.path.exists(_license_file_path):
        logger.log(f"❌ Error: The file '{_license_file_path}' was not found.")
        return None

    try:
        # Read license file content
        with open(_license_file_path, 'rb') as f:
            license_content = f.read()

        # Encode content to base64
        license_b64 = base64.b64encode(license_content).decode('utf-8')

        # Read all existing data
        rows = []
        with open(_settings_csv_file_path, 'r', newline='') as f:
            reader = csv.reader(f, quotechar='#')
            rows = list(reader)

        license_namespace_header = ['license', 'namespace', '', '']
        license_key_row = ['db_lic_key', 'data', 'base64', license_b64]

        header_exists = False
        key_index = -1

        # Check for existence
        for i, row in enumerate(rows):
            if len(row) >= 2 and row[0] == 'license' and row[1] == 'namespace':
                header_exists = True
            if len(row) >= 1 and row[0] == 'db_lic_key':
                key_index = i

        if key_index != -1:
            # Update existing key
            rows[key_index] = license_key_row
            logger.log(f"Updated existing license key.")
        else:
            # Key does not exist
            if not header_exists:
                rows.append(license_namespace_header)
            rows.append(license_key_row)
            logger.log(f"Appended license key.")

        # Determine output file path
        output_file_path = _settings_csv_file_path
        if create_new_file:
            temp_dir = tempfile.gettempdir()
            base, ext = os.path.splitext(_settings_csv_file_path)
            output_file_name = f"settings_with_lic_added{ext}"
            output_file_path = os.path.join(temp_dir, output_file_name)
            logger.log(f"Creating new settings file: '{output_file_path}'")
        else:
            logger.log(f"Updating existing settings file: '{output_file_path}'")

        # Write back to CSV file
        with open(output_file_path, 'w', newline='') as f:
            writer = csv.writer(f, quotechar='#')
            writer.writerows(rows)

        logger.log(f"✅ Created combined license and settings file: '{output_file_path}'")
        return output_file_path

    except Exception as e:
        logger.log(f"❌ Error updating '{_settings_csv_file_path}': {e}")
        return None


def db_api_request_license_file(_activation_key: str, _token: str, _output_path=DLSE_LICENSE_FOLDER,
                                _license_type=DBLicenseType.ACTIVATED, _validity_days=0,
                                base_url: str = DLSE_LICENSE_SERVER_BASE_URL) -> str | None:
    """
    Requests the license file from the licensing server.

    :param _activation_key: Activation key from the ESP32.
    :param _token: Bearer token for the DroneBridge license server.
    :param _output_path: Directory where the downloaded license file is stored.
        Evaluation licenses use a temporary directory when this is left at the
        default ``DLSE_LICENSE_FOLDER`` so they do not enter the offline cache.
    :param _license_type: Type of license to request.
    :param _validity_days: Validity period for evaluation licenses.
    :param base_url: License server base URL. A full ``/api/license/generate``
        URL is accepted for compatibility with existing callers.
    :return: Path-safe downloaded license file path, or ``None`` when the server
        request, response validation, or file write fails.
    """
    logger = DBLogger()
    license_generate_url = db_build_dlse_license_generate_url(base_url)
    output_path = _output_path
    if _license_type == DBLicenseType.EVALUATION and _output_path == DLSE_LICENSE_FOLDER:
        output_path = os.path.join(tempfile.gettempdir(), "dronebridge_evaluation_licenses")
    params = {
        "activationKey": _activation_key,
        "licenseType": _license_type.value,
        "validityDays": str(_validity_days),
    }
    headers = {
        "Authorization": f"Bearer {_token}"
    }

    # Hardening: retry transient failures (network/5xx/429) up to 3 attempts, use timeouts, validate download
    max_attempts = 3
    connect_timeout_s = 5
    read_timeout_s = 30

    for attempt in range(1, max_attempts + 1):
        try:
            logger.log(f"Requesting license from {license_generate_url}... (attempt {attempt}/{max_attempts})")
            response = requests.get(
                license_generate_url,
                params=params,
                headers=headers,
                stream=True,
                timeout=(connect_timeout_s, read_timeout_s),
            )

            status = response.status_code

            if status == 200:
                # Try to get filename from header if available, else use default
                filename = f"{_activation_key}.dlselic"
                cd = response.headers.get("Content-Disposition", "")
                if "filename=" in cd:
                    filename = cd.split("filename=", 1)[1].strip().strip('"').strip()

                if output_path:
                    os.makedirs(output_path, exist_ok=True)

                # Make file name path safe! BASE64 may contain "/" characters that need to be escaped by replacing them with "_"
                safe_filename = filename.replace("/", "_")
                safe_filename = os.path.join(output_path, safe_filename)

                bytes_written = 0
                with open(safe_filename, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if not chunk:  # keep-alive chunks
                            continue
                        f.write(chunk)
                        bytes_written += len(chunk)

                response.close()

                if bytes_written <= 0:
                    logger.log("❌ License download returned 200 but contained no data.")
                    try:
                        os.remove(safe_filename)
                    except OSError:
                        pass
                    # retry (could be a transient/proxy issue)
                else:
                    logger.log(f"✅ License generated and saved to '{safe_filename}'")
                    return safe_filename

            else:
                # Read a small body safely for diagnostics (avoid huge logs)
                try:
                    resp_text = response.text
                    if resp_text and len(resp_text) > 2000:
                        resp_text = resp_text[:2000] + "...<truncated>"
                except Exception:
                    resp_text = "<unavailable>"
                finally:
                    try:
                        response.close()
                    except Exception:
                        pass

                logger.log(f"❌ Failed to generate license. Status Code: {status}")
                logger.log(f"Response: {resp_text}")

                # Retry only on typical transient statuses
                if status not in (429, 500, 502, 503, 504):
                    return None

        except (requests.Timeout, requests.ConnectionError, requests.RequestException) as e:
            logger.log(f"❌ Request error: {e}")
        except OSError as e:
            # filesystem write errors are not transient in most cases -> don't spin retries
            logger.log(f"❌ File error while saving license: {e}")
            return None
        except Exception as e:
            logger.log(f"❌ Error: {e}")

        # Backoff before next attempt (except after the last one)
        if attempt < max_attempts:
            time.sleep(1.0 * attempt)

    return None

def db_parameters_generate_binary(_path_to_settings_csv: str, partition_size="0x6000") -> str | None:
    """
    Generate a NVS binary partition from a settings CSV file.

    :param _path_to_settings_csv: Path to the input settings CSV file.
    :param partition_size: NVS partition size passed to the generator.
    :return: Path to the generated ``.bin`` file, or ``None`` when the input
        file or generator tool is unavailable or generation fails.
    """
    logger = DBLogger()
    script_dir = os.path.dirname(os.path.abspath(__file__))
    nvs_tool_path = os.path.join(script_dir, "esp-idf-nvs-partition-gen", "esp_idf_nvs_partition_gen", "nvs_partition_gen.py")

    if not os.path.exists(_path_to_settings_csv):
        logger.log(f"❌ Error: Input CSV file '{_path_to_settings_csv}' not found")
        return None

    output_bin = os.path.splitext(_path_to_settings_csv)[0] + ".bin"

    if os.path.exists(nvs_tool_path):
        cmd = [
            sys.executable,
            nvs_tool_path,
            "generate",
            _path_to_settings_csv,
            output_bin,
            partition_size
        ]
    elif importlib.util.find_spec("esp_idf_nvs_partition_gen") is not None:
        cmd = [
            sys.executable,
            "-m",
            "esp_idf_nvs_partition_gen",
            "generate",
            _path_to_settings_csv,
            output_bin,
            partition_size
        ]
    else:
        logger.log(f"❌ Error: NVS partition generator tool not found at '{nvs_tool_path}' or as installed module")
        return None

    logger.log(f"Generating binary from '{_path_to_settings_csv}'...")
    try:
        # Run the script and capture output
        result = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        print(result.stdout)
        logger.log(f"✅ Successfully created '{output_bin}'")
        return output_bin
    except subprocess.CalledProcessError as e:
        logger.log(f"❌ Error generating binary: {e}")
        logger.log("STDOUT:", e.stdout)
        logger.log("STDERR:", e.stderr)
        return None
    except Exception as e:
        logger.log(f"❌ Error executing NVS tool: {e}")
        return None

def db_flash_binaries(serial_port: str, address_binary_map: dict, baud_rate=460800) -> bool:
    """
    Flashes binaries to the ESP32 using esptool.
    :param serial_port: Serial port of the ESP32 (e.g. COM3 or /dev/ttyUSB0)
    :param address_binary_map: Dictionary mapping address (int or hex string) to file path
                               Example: {0x1000: 'bootloader.bin', "0x9000": 'partition-table.bin'}
    :param baud_rate: Baud rate for flashing (default 460800)
    :return: True if successful, False otherwise
    """
    logger = DBLogger()
    if not address_binary_map:
        logger.log("Error: No binaries provided for flashing.")
        return False

    # Verify files exist
    for addr, path in address_binary_map.items():
        if not os.path.exists(path):
            logger.log(f"Error: File not found '{path}' for address {addr}")
            return False

    cmd = [
        sys.executable, "-m", "esptool",
        "--chip", "auto",
        "--port", serial_port,
        "--baud", str(baud_rate),
        "write-flash",
        "-z"
    ]

    # Add addresses and files
    for address, file_path in address_binary_map.items():
        cmd.append(str(address))
        cmd.append(file_path)

    logger.log(f"Starting flash operation on {serial_port}...")
    try:
        # Using subprocess to isolate esptool execution
        subprocess.run(cmd, check=True)
        logger.log("✅ Flashing completed successfully!")
        return True
    except subprocess.CalledProcessError as e:
        logger.log(f"❌ Flashing failed with error code {e.returncode}")
        return False
    except Exception as e:
        logger.log(f"❌ An error occurred: {e}")
        return False

class FileWithProgress(object):
    """
    Helper class that provides access to a file with progress bars.
    """
    def __init__(self, file_path, callback):
        self._file = open(file_path, 'rb')
        self._callback = callback
        self._total = os.path.getsize(file_path)
        self._sent = 0
        self._tqdm_instance = tqdm(
            total=self._total,
            unit='B',
            unit_scale=True,
            desc='Uploading'
        )

    def __len__(self):
        return self._total

    def read(self, chunk_size):
        chunk = self._file.read(chunk_size)
        self._sent += len(chunk)
        self._tqdm_instance.update(len(chunk))
        return chunk

    def close(self):
        self._file.close()
        self._tqdm_instance.close()

    # --- Context Manager Protocol ---
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


def progress_callback(sent, total):
    """This function updates the progress bar"""
    if not hasattr(progress_callback, 'tqdm_instance'):
        progress_callback.tqdm_instance = tqdm(total=total, unit='B', unit_scale=True, desc='Uploading')

    progress_callback.tqdm_instance.update(sent - progress_callback.tqdm_instance.n)


def upload_binary_file_with_progress(file_path, url):
    """
    Loads a binary file and posts it to a URL with a progress bar.
    """
    logger = DBLogger()
    try:
        with FileWithProgress(file_path, None) as data: # The callback is now handled internally
            response = requests.post(url, data=data)
            response.raise_for_status()
            return response
    except Exception as e:
        logger.log(f"\n❌ Upload failed: {e}")
        raise


def validate_ip(ip_string: str) -> bool:
    """
    Validates an IP address (both IPv4 and IPv6).
    Returns True if the IP is valid, False otherwise.
    """
    try:
        ipaddress.ip_address(ip_string)
        return True
    except ValueError:
        return False


def db_csv_update_parameters(_csv_settings_file_path: str, _index: int, new_ip=None, new_hostname=None, new_ssid_ap=None) -> bool:
    """
    Reads the CSV given with _csv_settings_file_path
    If new_ip is None and ip_sta parameter is not empty:
        Updates the last octet if the ip_sta parameter to the given _index: ip_sta=192.168.50.3 if _index was 3
    else if ip_sta parameter is not empty:
        Sets ip_sta to new_ip

     If new_hostname is None:
        Appends/Updates the hostname parameter with _index: wifi_hostname=Drone -> wifi_hostname=Drone3
    else:
        Sets wifi_hostname to new_hostname

    If new_ssid_ap is None:
        Appends/Updates the ssid_ap parameter with _index: ssid_ap=SSIDDrone34 -> ssid_ap=SSIDDrone3
    else:
        Sets ssid_ap to new_ssid_ap

    The given _index will overwrite existing numbers at the end of the parameter value

    In case the static IP or hostname are not configured in the csv given by _csv_settings_file_path this will be skipped.
    Saves the file.
    Validates IPv4 addresses to prevent wrong configuration.

    Returns True if successful, False otherwise.
    """
    logger = DBLogger()
    if not os.path.exists(_csv_settings_file_path):
        logger.log(f"Error: The file '{_csv_settings_file_path}' was not found.")
        return False

    comments = []
    data_rows = []
    fieldnames = None

    # Read the data from the CSV file
    try:
        with open(_csv_settings_file_path, 'r', newline='') as f:
            # We read the file line-by-line first
            for line in f:
                if line.lstrip().startswith('#'):
                    comments.append(line)  # Store the comment line as-is
                elif not fieldnames:
                    # The first non-comment line is our header
                    fieldnames = line.strip().split(',')
                else:
                    # Use DictReader logic for the data
                    reader = csv.DictReader([line], fieldnames=fieldnames)
                    data_rows.append(next(reader))
    except Exception as e:
        logger.log(f"Error reading '{_csv_settings_file_path}': {e}")
        return False

    ip_updated = False
    hostname_updated = False
    ssid_ap_updated = False

    # Update parameters according to documentation
    for row in data_rows:
        if row['key'] == 'ip_sta':
            if new_ip is None:
                if validate_ip(row['value']):
                    # Update last octet to _index
                    try:
                        ip_parts = row['value'].split('.')
                        ip_parts[-1] = str(_index)
                        _ip_val = '.'.join(ip_parts)
                        if validate_ip(_ip_val):
                            row['value'] = _ip_val
                            logger.log(f"Updated ip_sta to: {row['value']}")
                            ip_updated = True
                        else:
                            logger.log(f"Proposed new static IP address '{_ip_val}' is invalid.")
                            return False
                    except (ValueError, IndexError) as e:
                        logger.log(f"Could not parse IP address '{row['value']}': {e}")
                        return False
                else:
                    logger.log("Skipping update of ip_sta since it is not set in the settings or the initially given IP address is not valid.")
                    ip_updated = False
            elif validate_ip(new_ip):
                # Use given IP
                row['value'] = new_ip
                logger.log(f"Updated ip_sta to: {row['value']}")
                ip_updated = True
            else:
                logger.log(f"Given IP address '{new_ip}' is invalid.")
                return False

        elif row['key'] == 'wifi_hostname':
            if new_hostname is None:
                # Strip existing numbers from the end and append _index
                original_value = row['value']
                base_hostname = original_value.rstrip('0123456789')
                row['value'] = f"{base_hostname}{_index}"
                logger.log(f"Updated wifi_hostname to: {row['value']}")
                hostname_updated = True
            else:
                row['value'] = new_hostname
                logger.log(f"Updated wifi_hostname to: {row['value']}")
                hostname_updated = True

        elif row['key'] == 'ssid_ap':
            if new_ssid_ap is None:
                # Strip existing numbers from the end and append _index
                original_value = row['value']
                base_ssid = original_value.rstrip('0123456789')
                row['value'] = f"{base_ssid}{_index}"
                logger.log(f"Updated ssid_ap to: {row['value']}")
                ssid_ap_updated = True
            else:
                row['value'] = new_ssid_ap
                logger.log(f"Updated ssid_ap to: {row['value']}")
                ssid_ap_updated = True

    if not ip_updated:
        logger.log("⚠️ Did not update ip_sta")
    if not ssid_ap_updated:
        logger.log("⚠️ Did not update ssid_ap")
    if not hostname_updated:
        logger.log("⚠️ Did not update wifi_hostname")

    if not ip_updated and not hostname_updated and not ssid_ap_updated:
        logger.log("ERROR: Did not update any parameters")
        return False
    else:
        # Write the modified data back to the CSV file
        try:
            with open(_csv_settings_file_path, 'w', newline='') as f:
                # Write the comments back at the top
                f.writelines(comments)

                # Write the CSV data
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(data_rows)
            logger.log(f"Successfully saved changes to '{_csv_settings_file_path}'.")
            return True
        except Exception as e:
            logger.log(f"Error writing to '{_csv_settings_file_path}': {e}")
            return False


def db_api_add_custom_udp(_drone_bridge_url: str, _udp_client_target_ip: str, _udp_client_target_port: int, _save_udp_to_nvm=True) -> bool:
    """
    Will add a custom UDP client to the ESP32 UDP broadcast list. Equals to adding a UDP target via the "+" in the web interface.
    :param _drone_bridge_url: IP address of the ESP32. e.g. "http://192.168.10.4/"
    :param _udp_client_target_ip: IP address UDP target. Where to send the UDP packets to. e.g. "192.168.10.4
    :param _udp_client_target_port Port address UDP target. Where to send the UDP packets to. e.g. 15540
    :param _save_udp_to_nvm: Save to NVM to persist across reboots.
    :return: True if successful, False otherwise.
    """
    target_url = urljoin(_drone_bridge_url, 'api/settings/clients/udp')
    data = {
        "ip": _udp_client_target_ip,
        "port": _udp_client_target_port,
        "save": _save_udp_to_nvm
    }
    # Send the POST request
    response = requests.post(target_url, json=data)

    # Check if the request was successful
    if response.status_code == 200:
        print("Request successful.")
        print(response.content.decode())
        return True
    else:
        print(f"Request failed with status code: {response.status_code}")
        print(response.content.decode())
        return False

def db_api_get_info(_drone_bridge_url: str) -> dict | None:
    """
    Fetch system/build info from the ESP32 REST API.

    OpenAPI: GET /api/system/info -> application/json (SystemInfo)
    Returns:
        Parsed JSON dict on success, otherwise None.
    """
    logger = DBLogger()
    target_url = urljoin(_drone_bridge_url, "api/system/info")

    max_attempts = 4
    connect_timeout_s = 3
    read_timeout_s = 5

    for attempt in range(1, max_attempts + 1):
        try:
            logger.log(f"Requesting system info from {target_url} (attempt {attempt}/{max_attempts})...")
            resp = requests.get(
                target_url,
                headers={"Accept": "application/json"},
                timeout=(connect_timeout_s, read_timeout_s),
            )

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError as e:
                    logger.log(f"❌ Invalid JSON in response from {target_url}: {e}")
                    data = None
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass

                if isinstance(data, dict):
                    return data

                logger.log(f"❌ Expected JSON object from {target_url}, got: {type(data).__name__}")
                return None

            # Non-200: log and retry only if likely transient
            status = resp.status_code
            try:
                body_preview = resp.text
                if body_preview and len(body_preview) > 500:
                    body_preview = body_preview[:500] + "...<truncated>"
            except Exception:
                body_preview = "<unavailable>"
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

            logger.log(f"❌ GET {target_url} failed with HTTP {status}. Response: {body_preview}")

            if status not in (429, 500, 502, 503, 504):
                return None

        except (requests.Timeout, requests.ConnectionError, requests.RequestException) as e:
            logger.log(f"❌ Request error while calling {target_url}: {e}")
        except Exception as e:
            logger.log(f"❌ Unexpected error while calling {target_url}: {e}")

        if attempt < max_attempts:
            time.sleep(0.5 * (2 ** (attempt - 1)))

    return None

def db_api_add_static_ip(_drone_bridge_url: str, _static_ip: str, _static_ip_netmask: str, _static_ip_gateway: str) -> bool:
    """
    Sets a static IP for the ESP32. Only applies in Wi-Fi client mode.

    :param _drone_bridge_url: IP address of the ESP32. e.g. "http://192.168.10.4/"
    :param _static_ip: Static IP to set. e.g. "192.198.10.66"
    :param _static_ip_netmask: Static IP to set. e.g. "255.255.255.0"
    :param _static_ip_gateway: Static IP to set. e.g. "192.198.10.1"
    :return: True in case of success, False otherwise.
    """
    target_url = urljoin(_drone_bridge_url, 'api/settings/static-ip')
    data = {
        "ip_sta": _static_ip,  # static ip
        "ip_sta_netmsk": _static_ip_netmask,   # netmask
        "ip_sta_gw": _static_ip_gateway # gateway ip
    }
    # Send the POST request
    response = requests.post(target_url, json=data)

    # Check if the request was successful
    if response.status_code == 200:
        print("Static IP request successful.")
        print(response.content.decode())
        return True
    else:
        print(f"Static IP request failed with status code: {response.status_code}")
        print(response.content.decode())
        return False



def db_api_reset_static_ip(_drone_bridge_url: str) -> bool:
    """
    Resets the static IP for the ESP32. After the reboot static IP is disabled for the ESP32.
    Only applies in Wi-Fi client mode.

    :param _drone_bridge_url: IP address of the ESP32. e.g. "http://192.168.10.4/"
    :return: True in case of success, False otherwise.
    """
    target_url = urljoin(_drone_bridge_url, 'api/settings/static-ip')
    data = {
        "ip_sta": "",
        "ip_sta_netmsk": "",
        "ip_sta_gw": ""
    }
    # Send the POST request
    response = requests.post(target_url, json=data)

    # Check if the request was successful
    if response.status_code == 200:
        print("Request successful.")
        print(response.content.decode())
        return True
    else:
        print(f"Request failed with status code: {response.status_code}")
        print(response.content.decode())
        return False


def _www_ota_failure_message(response: requests.Response) -> str | None:
    """Return the device's rejection message, including for JSON sent as text/html."""
    try:
        payload = response.json()
    except ValueError:
        return None

    if isinstance(payload, dict) and payload.get("status") == "failed":
        message = payload.get("msg")
        return message if isinstance(message, str) and message else "Web interface update failed"
    return None


def db_api_ota_perform_www_update(_drone_bridge_url, _path_www_file) -> bool:
    """
    Upload www.bin and return False if HTTP or the device reports failure.

    :param _drone_bridge_url: IP address of the ESP32. e.g. "http://192.168.10.4/"
    :param _path_www_file: File path to www file (.bin) that you want to upload
    :return: True in case of success, False otherwise.
    """
    url = urljoin(_drone_bridge_url, 'update/www')
    try:
        with open(_path_www_file, 'rb') as f:
            file_data = f.read()
    except FileNotFoundError as e:
        print(f"Error: The file '{_path_www_file}' was not found.")
        return False

    # Send the POST request
    response = requests.post(url, data=file_data)

    failure_message = _www_ota_failure_message(response)
    if failure_message is not None:
        print(f"Web interface update rejected: {failure_message}")
        return False

    # Check if the request was successful
    if response.status_code == 200:
        print("Request successful.")
        print(response.content.decode())
        return True
    else:
        print(f"Request failed with status code: {response.status_code}")
        print(response.content.decode())
        return False


def db_api_ota_perform_app_update_with_progress(_drone_bridge_url, _path_app_file) -> bool:
    """
    Upload app file for OTA with progress bar feedback

    :param _drone_bridge_url: URL of the DroneBridge ESP32 e.g. http://192.168.1.2/
    :param _path_app_file: File path to app file (.bin) that you want to upload
    :return: True in case of success, False otherwise.
    """
    target_url = urljoin(_drone_bridge_url, 'update/firmware')

    print(f"Uploading '{_path_app_file}' to '{target_url}' with progress...")
    try:
        response = upload_binary_file_with_progress(_path_app_file, target_url)
        print("\n✅ Upload successful!")
        print(f"Status Code: {response.status_code}\n{response.content.decode()}")
        return True
    except requests.exceptions.RequestException as e:
        print(f"\n❌ Upload failed: {e}")
        return False


class LicenseActivationError(Exception):
    """Non-retryable activation error"""
    pass

def db_api_create_request_session(retries: int = MAX_RETRIES,
                                      backoff_factor: float = BACKOFF_FACTOR) -> requests.Session:
    """Create session with automatic retries for transient errors."""
    session = requests.Session()
    retry_strategy = Retry(
        total=retries,
        backoff_factor=backoff_factor,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS", "POST"]
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def db_api_get_activation_key(session: requests.Session,
                                  device_ip: str) -> Optional[str]:
    """
    Fetch activation key from the ESP32 REST API with exponential backoff.

    :param session: Request session used for the ESP32 REST call.
    :param device_ip: ESP32 IP address without protocol.
    :return: Activation key, or ``None`` if the request permanently fails or
        the key is unavailable.
    """
    info_endpoint = "/api/system/info"
    endpoint = f"http://{device_ip}{info_endpoint}"

    for attempt in range(MAX_RETRIES):
        try:
            response = session.get(
                endpoint,
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()

            data = response.json()
            key = data.get("activation_key") or data.get("key")

            if not key:
                raise LicenseActivationError("API response missing activation_key")
            return key

        except requests.exceptions.RequestException:
            if attempt < MAX_RETRIES - 1:
                sleep_time = BACKOFF_FACTOR ** attempt
                time.sleep(sleep_time)
            else:
                return None
        except (LicenseActivationError, ValueError, KeyError):
            # Non-retryable: bad JSON or missing fields
            return None

    return None


def db_api_upload_license(session: requests.Session,
                              device_ip: str,
                              license_path: Path) -> Tuple[bool, str]:
    """
    Upload license to device with retries. Distinguishes retryable vs permanent failures.
    Returns: (success: bool, message: str)
    """
    license_endpoint = "/api/license"

    url = f"http://{device_ip}{license_endpoint}"

    for attempt in range(MAX_RETRIES):
        try:
            with open(license_path, 'rb') as f:
                license_data = f.read()

            response = session.post(
                url,
                data=license_data,
                headers={'Content-Type': 'application/octet-stream'},
                timeout=REQUEST_TIMEOUT
            )

            if response.status_code == 200:
                try:
                    result = response.json()
                    if result.get('success'):
                        return True, result.get('message', 'Activated')
                    else:
                        error = result.get('error', result.get('msg', 'Unknown'))
                        # Permanent errors: don't retry
                        if any(x in error.lower() for x in ['invalid', 'corrupt', 'format', 'wrong']):
                            return False, f"Permanent error: {error}"
                        raise requests.exceptions.RequestException(error)
                except ValueError:
                    return False, "Invalid JSON response from device"
            else:
                response.raise_for_status()

        except requests.exceptions.RequestException:
            if attempt < MAX_RETRIES - 1:
                time.sleep(BACKOFF_FACTOR ** attempt)
            else:
                return False, "Max retries exceeded"
        except Exception as e:
            return False, f"Unexpected error during upload of license: {e}"

    return False, "Upload failed"


def db_api_check_is_activated(session: requests.Session, device_ip: str) -> bool:
    """Check if device already has valid license to avoid redundant API calls."""
    try:
        info_endpoint = "/api/system/info"
        resp = session.get(f"http://{device_ip}{info_endpoint}", timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            lic_type = data.get('license_type', '').lower()
            # Check if already activated (not trial/unactivated)
            if 'activated' in lic_type:
                return True
    except Exception as e:
        print(f"Error checking activation status: {e}")
    return False


def db_mask_sensitive_value(value: str | None, visible_chars: int = 6) -> str:
    """
    Mask sensitive values for logs and UI status messages.

    :param value: Secret, activation key, token, or payload identifier to mask.
    :param visible_chars: Number of trailing characters to keep visible.
    :return: Masked string that preserves limited correlation value, or an empty string.
    """
    if not value:
        return ""
    if len(value) <= visible_chars:
        return "*" * len(value)
    return f"{'*' * (len(value) - visible_chars)}{value[-visible_chars:]}"


def db_api_get_json(session: requests.Session, device_ip: str, endpoint: str,
                    token: str | None = None, timeout: float = REQUEST_TIMEOUT) -> dict | None:
    """
    Fetch a JSON object from one ESP32 REST endpoint.

    :param session: Requests session used for retry configuration and connection reuse.
    :param device_ip: IPv4 address or hostname of the ESP32 without protocol.
    :param endpoint: REST path such as ``/api/system/info``.
    :param token: Optional bearer token to pass when the endpoint requires it.
    :param timeout: Request timeout in seconds.
    :return: Parsed JSON dictionary on HTTP 200, otherwise ``None``.
    """
    clean_endpoint = endpoint if endpoint.startswith("/") else f"/{endpoint}"
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        response = session.get(
            f"http://{device_ip}{clean_endpoint}",
            headers=headers,
            timeout=timeout,
        )
        if response.status_code != 200:
            return None
        data = response.json()
        if isinstance(data, dict):
            return data
    except (requests.RequestException, ValueError):
        return None
    return None


def db_api_update_settings(session: requests.Session, device_ip: str,
                           settings: dict[str, Any],
                           timeout: float = REQUEST_TIMEOUT,
                           logger: DBLogger | None = None) -> DBApiOperationResult:
    """
    Apply a partial settings dictionary through ``POST /api/settings``.

    :param session: Requests session used for retries and connection reuse.
    :param device_ip: ESP32 IPv4 address or hostname without protocol.
    :param settings: Parameter names and values to update. Unspecified values
        remain unchanged on the ESP32.
    :param timeout: Request timeout in seconds.
    :param logger: Optional logger used for sanitized diagnostics.
    :return: Structured success or failure result. Request errors are not raised.
    """
    active_logger = logger or DBLogger()
    if not isinstance(settings, dict) or not settings:
        return DBApiOperationResult(False, "No settings were supplied")
    if not isinstance(device_ip, str) or not device_ip.strip():
        return DBApiOperationResult(False, "Invalid device IP")

    try:
        encoded_size = len(
            requests.models.complexjson.dumps(settings).encode("utf-8")
        )
    except (TypeError, ValueError) as exc:
        return DBApiOperationResult(False, f"Settings are not JSON serializable: {exc}")
    if encoded_size >= 10240:
        return DBApiOperationResult(False, "Settings payload exceeds the 10,240 byte device limit")

    url = f"http://{device_ip.strip()}/api/settings"
    try:
        response = session.post(
            url,
            json=settings,
            headers={"Accept": "application/json"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        active_logger.log(f"Settings update failed for {device_ip}: {exc}")
        return DBApiOperationResult(False, str(exc))

    payload = None
    try:
        candidate = response.json()
        if isinstance(candidate, dict):
            payload = candidate
    except ValueError:
        pass
    message = ""
    if payload:
        message = str(payload.get("msg") or payload.get("message") or "")
    if not message:
        message = response.text[:500] if getattr(response, "text", "") else ""
    if response.status_code == 200:
        return DBApiOperationResult(
            True,
            message or "Settings accepted; device is rebooting",
            response.status_code,
            payload,
        )
    if response.status_code == 422 and not message:
        message = "Device rejected settings because the drone is armed"
    return DBApiOperationResult(
        False,
        message or f"Settings request failed with HTTP {response.status_code}",
        response.status_code,
        payload,
    )


_CSV_ENCODING_BY_TYPE = {
    bool: "u8",
    int: "i32",
    float: "string",
    str: "string",
}


def db_settings_to_csv(settings: dict[str, Any], output_path: str | Path) -> bool:
    """
    Export REST settings to the NVS-compatible ``key,type,encoding,value`` CSV format.

    The REST ``data_types`` metadata is used for CSV encodings and omitted from
    the output, along with metadata entries ending in ``_type``. Existing
    integer widths fall back to ``i32`` when ``data_types`` is unavailable.

    :param settings: Settings returned by ``GET /api/settings``.
    :param output_path: Destination CSV file path.
    :return: ``True`` when the file was written, otherwise ``False``.
    """
    if not isinstance(settings, dict):
        return False
    path = Path(output_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as csv_file:
            writer = csv.writer(csv_file)
            writer.writerow(["key", "type", "encoding", "value"])
            writer.writerow(["settings", "namespace", "", ""])
            data_types = settings.get("data_types")
            data_type_index = 0
            for key, value in settings.items():
                if key == "data_types" or key.endswith("_type"):
                    continue
                if isinstance(data_types, (list, tuple)) and data_type_index < len(data_types):
                    encoding = str(data_types[data_type_index])
                elif isinstance(data_types, dict) and key in data_types:
                    encoding = str(data_types[key])
                else:
                    encoding = _CSV_ENCODING_BY_TYPE.get(type(value), "string")
                data_type_index += 1
                if isinstance(value, bool):
                    value = int(value)
                writer.writerow([key, "data", encoding, value])
        return True
    except (OSError, csv.Error, TypeError):
        return False


def db_settings_from_csv(csv_path: str | Path) -> dict[str, Any] | None:
    """
    Load a settings template from an NVS-compatible CSV file.

    :param csv_path: Source CSV path containing ``key,type,encoding,value``.
    :return: Parsed settings dictionary, or ``None`` for malformed input.
    """
    path = Path(csv_path)
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as csv_file:
            reader = csv.DictReader(csv_file)
            if reader.fieldnames != ["key", "type", "encoding", "value"]:
                return None
            settings: dict[str, Any] = {}
            for row in reader:
                key = (row.get("key") or "").strip()
                row_type = (row.get("type") or "").strip()
                encoding = (row.get("encoding") or "").strip().lower()
                value = row.get("value") or ""
                if not key or row_type == "namespace":
                    continue
                if row_type != "data":
                    return None
                if encoding in {"u8", "i8", "u16", "i16", "u32", "i32", "u64", "i64"}:
                    settings[key] = int(value)
                elif encoding == "string":
                    settings[key] = value
                else:
                    return None
            return settings
    except (OSError, csv.Error, TypeError, ValueError):
        return None


def db_api_reboot_esp32_device(session: requests.Session, device_ip: str,
                               timeout: float = REQUEST_TIMEOUT,
                               logger: DBLogger | None = None) -> bool:
    """
    Reboot one ESP32 through the REST settings endpoint.

    :param session: Requests session used for retry configuration and connection reuse.
    :param device_ip: IPv4 address or hostname of the ESP32 without protocol.
    :param timeout: Request timeout in seconds.
    :param logger: Optional DBLogger instance. A shared logger is created when omitted.
    :return: ``True`` when ``POST /api/settings`` accepts the empty settings
        payload with HTTP 200, otherwise ``False``. Request failures are logged
        and are not raised.
    """
    active_logger = logger or DBLogger()
    if not device_ip or not isinstance(device_ip, str):
        active_logger.log("Invalid ESP32 IP address for REST reboot.")
        return False

    endpoint = f"http://{device_ip.strip()}/api/settings"
    try:
        response = session.post(
            endpoint,
            json={},
            headers={"Accept": "application/json"},
            timeout=timeout,
        )
    except requests.RequestException as e:
        active_logger.log(f"REST reboot request failed for {device_ip}: {e}")
        return False

    if response.status_code == 200:
        active_logger.log(f"REST reboot accepted by {device_ip}.")
        return True

    try:
        body_preview = response.text
        if body_preview and len(body_preview) > 500:
            body_preview = body_preview[:500] + "...<truncated>"
    except Exception:
        body_preview = "<unavailable>"
    active_logger.log(
        f"REST reboot failed for {device_ip} with HTTP {response.status_code}. Response: {body_preview}"
    )
    return False


def db_api_get_device_details(session: requests.Session, device_ip: str,
                              token: str | None = None, *,
                              cancel_event: Event | None = None) -> dict[str, Any]:
    """
    Fetch the REST data used by the UI detail panel for one ESP32.

    :param session: Requests session used for HTTP calls.
    :param device_ip: IPv4 address or hostname of the ESP32 without protocol.
    :param token: Optional bearer token for endpoints that require authentication.
    :param cancel_event: Optional signal to skip any remaining endpoint requests.
    :return: Dictionary with ``system_info``, ``settings``, ``stats``, and ``errors`` keys.
    """
    details: dict[str, Any] = {
        "ip": device_ip,
        "system_info": None,
        "settings": None,
        "stats": None,
        "errors": {},
    }
    endpoint_map = {
        "system_info": "/api/system/info",
        "settings": "/api/settings",
        "stats": "/api/system/stats",
    }
    for key, endpoint in endpoint_map.items():
        if cancel_event is not None and cancel_event.is_set():
            break
        data = db_api_get_json(session, device_ip, endpoint, token=token)
        if data is None:
            details["errors"][key] = f"Failed to fetch {endpoint}"
        else:
            details[key] = data
    return details


class _CallbackFileReader:
    """File-like request body that reports cumulative upload progress."""

    def __init__(self, path: Path, callback: Callable[[int, int], None] | None) -> None:
        """Open *path* and prepare progress callbacks for streamed reads."""
        self._file: BinaryIO = path.open("rb")
        self._total = path.stat().st_size
        self._sent = 0
        self._callback = callback

    def __len__(self) -> int:
        """Return the content length used by ``requests``."""
        return self._total

    def read(self, size: int = -1) -> bytes:
        """Read a chunk and report cumulative bytes sent."""
        chunk = self._file.read(size)
        self._sent += len(chunk)
        if self._callback:
            self._callback(self._sent, self._total)
        return chunk

    def close(self) -> None:
        """Close the underlying binary file."""
        self._file.close()

    def __enter__(self) -> "_CallbackFileReader":
        """Return this reader for context-manager use."""
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        """Close the file when the upload finishes."""
        self.close()


def db_api_ota_update_device(
        session: requests.Session,
        device_ip: str,
        release_path: str | Path | None = None,
        www_path: str | Path | None = None,
        firmware_path: str | Path | None = None,
        timeout: float = 120.0,
        wait_seconds: float = 2.0,
        progress_callback_fn: Callable[[DBOtaProgress], None] | None = None,
        logger: DBLogger | None = None) -> DBOtaUpdateResult:
    """
    Update one ESP32 web filesystem and application using the established OTA order.

    Either provide ``release_path`` so chip-specific binaries can be resolved,
    or provide both ``www_path`` and ``firmware_path``. The function validates
    all files before uploading and reports byte progress through the optional
    callback. If the device rejects the WWW upload, the firmware upload is skipped.
    A successful firmware upload causes the ESP32 to reboot.

    :param session: Requests session used for REST calls.
    :param device_ip: ESP32 IPv4 address or hostname without protocol.
    :param release_path: Optional DLSE release root containing chip folders.
    :param www_path: Optional explicit web filesystem image.
    :param firmware_path: Optional explicit application image.
    :param timeout: Timeout for each upload request in seconds.
    :param wait_seconds: Delay between WWW and application upload.
    :param progress_callback_fn: Optional progress notification callback.
    :param logger: Optional logger for sanitized diagnostics.
    :return: Structured OTA result. Network and validation failures are not raised.
    """
    active_logger = logger or DBLogger()

    def emit(stage: DBOtaStage, sent: int = 0, total: int = 0, message: str = "") -> None:
        if progress_callback_fn:
            progress_callback_fn(DBOtaProgress(device_ip, stage, sent, total, message))

    emit(DBOtaStage.VALIDATING, message="Validating OTA inputs")
    if not isinstance(device_ip, str) or not device_ip.strip():
        return DBOtaUpdateResult("", False, DBOtaStage.FAILED, "Invalid device IP")

    emit(DBOtaStage.INSPECTING, message="Reading device chip information")
    info = db_api_get_json(session, device_ip, "/api/system/info", timeout=min(timeout, 10.0))
    if not info:
        return DBOtaUpdateResult(device_ip, False, DBOtaStage.FAILED, "Could not read system information")
    chip_id = info.get("esp_chip_model")
    if not isinstance(chip_id, int) or not is_valid_supported_dlse_chip(chip_id):
        return DBOtaUpdateResult(
            device_ip, False, DBOtaStage.FAILED, f"Unsupported chip ID: {chip_id}", chip_id=chip_id
        )

    if release_path is not None:
        folder = db_get_bin_folder(chip_id)
        if not folder:
            return DBOtaUpdateResult(device_ip, False, DBOtaStage.FAILED, "No binary folder for chip", chip_id)
        binary_root = Path(release_path) / str(folder)
        resolved_www = binary_root / "www.bin"
        resolved_firmware = binary_root / "db_esp32.bin"
    else:
        resolved_www = Path(www_path) if www_path else Path()
        resolved_firmware = Path(firmware_path) if firmware_path else Path()

    if not resolved_www.is_file() or not resolved_firmware.is_file():
        return DBOtaUpdateResult(
            device_ip,
            False,
            DBOtaStage.FAILED,
            "Both WWW and application binaries must exist",
            chip_id,
            str(resolved_www),
            str(resolved_firmware),
        )

    uploads = (
        (DBOtaStage.UPLOADING_WWW, "/update/www", resolved_www),
        (DBOtaStage.UPLOADING_FIRMWARE, "/update/firmware", resolved_firmware),
    )
    for index, (stage, endpoint, path) in enumerate(uploads):
        emit(stage, 0, path.stat().st_size, f"Uploading {path.name}")
        try:
            with _CallbackFileReader(
                    path,
                    lambda sent, total, active_stage=stage: emit(active_stage, sent, total)) as body:
                response = session.post(
                    f"http://{device_ip.strip()}{endpoint}",
                    data=body,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=timeout,
                )
        except (OSError, requests.RequestException) as exc:
            active_logger.log(f"OTA upload failed for {device_ip} at {stage.value}: {exc}")
            emit(DBOtaStage.FAILED, message=str(exc))
            return DBOtaUpdateResult(
                device_ip, False, stage, str(exc), chip_id, str(resolved_www), str(resolved_firmware)
            )
        message = None
        if response.status_code != 200:
            message = f"{path.name} upload failed with HTTP {response.status_code}"
        elif stage == DBOtaStage.UPLOADING_WWW:
            message = _www_ota_failure_message(response)

        if message is not None:
            emit(DBOtaStage.FAILED, message=message)
            return DBOtaUpdateResult(
                device_ip, False, stage, message, chip_id, str(resolved_www), str(resolved_firmware)
            )
        if index == 0 and wait_seconds > 0:
            emit(DBOtaStage.WAITING, message="Waiting before application upload")
            time.sleep(wait_seconds)

    emit(DBOtaStage.COMPLETE, message="OTA update accepted; device is rebooting")
    return DBOtaUpdateResult(
        device_ip,
        True,
        DBOtaStage.COMPLETE,
        "OTA update accepted; device is rebooting",
        chip_id,
        str(resolved_www),
        str(resolved_firmware),
    )


def db_scan_for_esp32_devices_by_ip_range(subnet_mask: str = "192.168.1.0/24",
                                          timeout: float = 1.0,
                                          max_workers: int = 20, *,
                                          cancel_event: Event | None = None) -> list[dict[str, Any]]:
    """
    Discover ESP32 devices by probing ``GET /api/system/info`` across an IPv4 range.

    :param subnet_mask: IPv4 CIDR such as ``192.168.1.0/24``.
    :param timeout: Per-host HTTP request timeout in seconds.
    :param max_workers: Maximum concurrent probes used to avoid flooding the network.
    :param cancel_event: Optional signal to stop scheduling probes and return results collected so far.
    :return: List of discovered device dictionaries with at least ``ip`` and ``system_info``.
    """
    logger = DBLogger()
    try:
        network = ipaddress.ip_network(subnet_mask, strict=False)
    except ValueError as e:
        logger.log(f"Invalid subnet mask: {e}")
        return []

    workers = max(1, min(max_workers, 64))
    hosts = iter(network.hosts())
    found_devices: list[dict[str, Any]] = []

    def probe_host(host_ip: str) -> dict[str, Any] | None:
        """Return device info for one IP, or None when cancelled or unreachable."""
        if cancel_event is not None and cancel_event.is_set():
            return None
        probe_session = db_api_create_request_session(retries=0, backoff_factor=0)
        try:
            data = db_api_get_json(probe_session, host_ip, "/api/system/info", timeout=timeout)
            if data is None:
                return None
            return {
                "ip": host_ip,
                "system_info": data,
                "activation_key": data.get("activation_key") or data.get("key"),
                "mac": data.get("esp_mac"),
            }
        finally:
            probe_session.close()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {}

        def submit_next() -> None:
            """Submit one host if the scan is active and the address range has more hosts."""
            if cancel_event is not None and cancel_event.is_set():
                return
            host = next(hosts, None)
            if host is not None:
                host_ip = str(host)
                future_map[executor.submit(probe_host, host_ip)] = host_ip

        for _ in range(workers):
            submit_next()
        while future_map:
            completed, _ = wait(future_map, return_when=FIRST_COMPLETED)
            if cancel_event is not None and cancel_event.is_set():
                break
            for future in completed:
                host_ip = future_map.pop(future)
                try:
                    device = future.result()
                except Exception as e:
                    logger.log(f"HTTP discovery error for {host_ip}: {e}")
                else:
                    if device is not None:
                        found_devices.append(device)
                submit_next()

    found_devices.sort(key=lambda item: ipaddress.ip_address(item["ip"]))
    logger.log(f"\tFound {len(found_devices)} ESP32 device(s) via HTTP scan.")
    return found_devices


def db_api_activate_dlse_device(device: Dict[str, Any], session: requests.Session, token: str,
                                processed_keys: Set[str] | None = None,
                                successful_ips: Set[str] | None = None,
                                license_type: DBLicenseType = DBLicenseType.ACTIVATED,
                                validity_days: int = 0,
                                logger: DBLogger | None = None) -> DBLicenseActivationResult:
    """
    Activate a single DLSE ESP32 over the REST API using the established batch flow.

    :param device: Device dictionary containing at least an ``ip`` key and optionally ``sys_id``.
    :param session: Requests session used for ESP32 HTTP requests.
    :param token: DroneBridge license server token. It is not logged by this function.
    :param processed_keys: Optional activation-key set used to skip duplicate devices.
    :param successful_ips: Optional IP set updated when activation succeeds or is already active.
    :param license_type: License kind to request from the license server.
    :param validity_days: Evaluation validity in days. Use ``60`` for UI evaluation licenses.
    :param logger: Optional DBLogger instance. A shared logger is created when omitted.
    :return: Structured activation result for UI display and CLI summaries.
    """
    active_logger = logger or DBLogger()
    device_ip = device.get("ip")
    sys_id = device.get("sys_id")
    if not device_ip or not isinstance(device_ip, str):
        return DBLicenseActivationResult(
            device_ip="",
            sys_id=sys_id,
            success=False,
            status=DBLicenseActivationStatus.FAILED,
            message="Invalid device IP",
        )
    if not token or token == "<Add Token here or as an environment variable DRONEBRIDGE_SECRET_TOKEN or as command line argument --token>":
        return DBLicenseActivationResult(
            device_ip=device_ip,
            sys_id=sys_id,
            success=False,
            status=DBLicenseActivationStatus.FAILED,
            message="Missing DroneBridge license server token",
        )

    keys_seen = processed_keys if processed_keys is not None else set()
    ips_seen = successful_ips if successful_ips is not None else set()

    try:
        activation_key = db_api_get_activation_key(session, device_ip)
        masked_key = db_mask_sensitive_value(activation_key)
        if not activation_key:
            active_logger.log(f"Failed to get activation key for {device_ip}")
            return DBLicenseActivationResult(
                device_ip=device_ip,
                sys_id=sys_id,
                success=False,
                status=DBLicenseActivationStatus.FAILED,
                message="Failed to get activation key",
            )

        if activation_key in keys_seen:
            active_logger.log(f"Skipping duplicate activation key for {device_ip}: {masked_key}")
            return DBLicenseActivationResult(
                device_ip=device_ip,
                sys_id=sys_id,
                success=True,
                status=DBLicenseActivationStatus.SKIPPED_DUPLICATE,
                message="Activation key was already processed",
                activation_key=activation_key,
            )

        if db_api_check_is_activated(session, device_ip):
            active_logger.log(f"Already activated: {device_ip} - SYS_ID: {sys_id} - {masked_key}")
            ips_seen.add(device_ip)
            keys_seen.add(activation_key)
            return DBLicenseActivationResult(
                device_ip=device_ip,
                sys_id=sys_id,
                success=True,
                status=DBLicenseActivationStatus.ALREADY_ACTIVATED,
                message="Device is already activated",
                activation_key=activation_key,
            )

        lic_path = db_api_request_license_file(
            activation_key,
            token,
            _license_type=license_type,
            _validity_days=validity_days,
        )
        if lic_path is None:
            active_logger.log(f"Failed to get license file from server for {device_ip}: {masked_key}")
            return DBLicenseActivationResult(
                device_ip=device_ip,
                sys_id=sys_id,
                success=False,
                status=DBLicenseActivationStatus.FAILED,
                message="Failed to get license file from server",
                activation_key=activation_key,
            )

        remove_downloaded_license = license_type == DBLicenseType.EVALUATION

        license_valid, _license_info = db_dlse_validate_license(lic_path, match_activation_key=activation_key)
        if not license_valid:
            active_logger.log(f"Downloaded license failed validation for {device_ip}: {masked_key}")
            if remove_downloaded_license:
                try:
                    os.remove(lic_path)
                except OSError as e:
                    active_logger.log(f"Failed to remove temporary evaluation license {lic_path}: {e}")
            return DBLicenseActivationResult(
                device_ip=device_ip,
                sys_id=sys_id,
                success=False,
                status=DBLicenseActivationStatus.FAILED,
                message="Downloaded license failed validation",
                activation_key=activation_key,
                license_path=None if remove_downloaded_license else lic_path,
            )

        success, msg = db_api_upload_license(session, device_ip, Path(lic_path))
        if remove_downloaded_license:
            try:
                os.remove(lic_path)
            except OSError as e:
                active_logger.log(f"Failed to remove temporary evaluation license {lic_path}: {e}")
        if success:
            active_logger.log(f"Activated {device_ip} - {masked_key}")
            ips_seen.add(device_ip)
            keys_seen.add(activation_key)
            return DBLicenseActivationResult(
                device_ip=device_ip,
                sys_id=sys_id,
                success=True,
                status=DBLicenseActivationStatus.ACTIVATED,
                message=msg,
                activation_key=activation_key,
                license_path=None if remove_downloaded_license else lic_path,
            )

        active_logger.log(f"Failed to activate {device_ip}: {msg}")
        return DBLicenseActivationResult(
            device_ip=device_ip,
            sys_id=sys_id,
            success=False,
            status=DBLicenseActivationStatus.FAILED,
            message=msg,
            activation_key=activation_key,
            license_path=None if remove_downloaded_license else lic_path,
        )

    except Exception as e:
        active_logger.log(f"Error processing {device_ip}: {e}")
        return DBLicenseActivationResult(
            device_ip=device_ip,
            sys_id=sys_id,
            success=False,
            status=DBLicenseActivationStatus.FAILED,
            message=f"Unexpected activation error: {e}",
        )


def db_csv_merge_user_parameters_with_release(_user_csv_path: str, _release_path: str) -> str | None:
    """
    Merges user parameter values into the release parameter file.
    Takes parameter values from the user's CSV and copies them into a copy of the release CSV.
    Detects and reports missing or obsolete parameters.

    :param _user_csv_path: Path to the user's parameter CSV file
    :param _release_path: Path to the release root directory (e.g., "DroneBridge_ESP32DLSE_BETA3")
    :return: Path to the merged CSV file or None if an error occurs
    """
    logger = DBLogger()
    release_csv_path = os.path.join(_release_path, "db_show_params.csv")

    # Verify both files exist
    if not os.path.exists(_user_csv_path):
        logger.log(f"❌ Error: User parameter file '{_user_csv_path}' not found.")
        return None

    if not os.path.exists(release_csv_path):
        logger.log(f"❌ Error: Release parameter file '{release_csv_path}' not found.")
        return None

    try:
        # Read user parameters
        user_params = {}
        user_namespaces = []
        with open(_user_csv_path, 'r', newline='') as f:
            # Read all lines and filter out comments and empty lines
            all_lines = f.readlines()
            non_comment_lines = [line for line in all_lines if line.strip() and not line.lstrip().startswith('#')]

            reader = csv.DictReader(non_comment_lines)
            for row in reader:
                if not row: continue
                key = (row.get('key') or '').strip()
                if not key: continue

                if (row.get('type') or '').strip() == 'namespace':
                    user_namespaces.append(key)
                else:
                    user_params[key] = row

        # Read release parameters
        release_params = {}
        release_rows = []
        release_namespaces = []
        with open(release_csv_path, 'r', newline='') as f:
            # Read all lines and filter out comments and empty lines
            all_lines = f.readlines()
            non_comment_lines = [line for line in all_lines if line.strip() and not line.lstrip().startswith('#')]

            reader = csv.DictReader(non_comment_lines)
            fieldnames = reader.fieldnames
            for row in reader:
                if not row: continue
                key = (row.get('key') or '').strip()
                if not key: continue

                if (row.get('type') or '').strip() == 'namespace':
                    release_namespaces.append(key)
                else:
                    release_params[key] = row
                release_rows.append(row)

        # Detect parameter differences
        user_keys = set(user_params.keys())
        release_keys = set(release_params.keys())

        missing_in_user = release_keys - user_keys
        obsolete_in_user = user_keys - release_keys

        # Report differences
        if missing_in_user:
            logger.log(f"⚠️  Warning: {len(missing_in_user)} parameter(s) are used by the downloaded release but not found/set in the file you provided:")
            logger.log(f"    Check and add these parameters to your settings file with the desired values. Otherwise the firmware will assume the default parameter value which may lead to unexpected behavior!")
            for key in sorted(missing_in_user):
                if key:  # Skip empty keys
                    logger.log(f"   - {key}")

        if obsolete_in_user:
            logger.log(f"⚠️  Warning: {len(obsolete_in_user)} parameter(s) are specified in your settings file are not found in release settings file:")
            logger.log(f"    These parameters likely became obsolete in the release or you have made an error in your settings file. They will be ignored. Consider removing them from your settings file.")
            for key in sorted(obsolete_in_user):
                if key:  # Skip empty keys
                    logger.log(f"   - {key}")

        if not missing_in_user and not obsolete_in_user:
            logger.log("✅ User parameters match release parameters perfectly.")

        # Create merged CSV: Start with release structure, update with user values
        merged_rows = []
        for row in release_rows:
            key = (row.get('key') or '').strip()
            if key in user_params:
                # Use user's value for this parameter
                merged_row = row.copy()
                merged_row['value'] = user_params[key].get('value', '')
                merged_rows.append(merged_row)
            else:
                # Keep release default
                merged_rows.append(row)

        # Create output filename
        base, ext = os.path.splitext(_user_csv_path)
        temp_dir = tempfile.gettempdir()
        output_path = os.path.join(temp_dir, f"merged_settings{ext}")

        # Write merged CSV
        with open(output_path, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(merged_rows)

        logger.log(f"✅ Created merged parameter file: '{output_path}'")
        return output_path

    except Exception as e:
        logger.log(f"❌ Error merging parameters: {e}")
        return None


# ToDo: Add script that acts just like the export button in the webinterface. Generating a settings .csv from the current config using the REST:API

FIRMWARE_VERSION_TYPES = {
    0:   "dev",
    64:  "alpha",
    128: "beta",
    192: "rc",
    255: "official",
}

def decode_flight_sw_version(flight_sw_version):
    """
    Decodes a flight software version identifier into its individual components such
    as major, minor, patch versions, release type, and formatted version string.

    :param flight_sw_version: An integer representing the encoded flight software
        version. The version contains major, minor, patch numbers, and release type
        packed in a 32-bit format.
    :return: A dictionary containing decoded software version details:
        - 'major': The major version number.
        - 'minor': The minor version number.
        - 'patch': The patch version number.
        - 'release_num': The release number corresponding to the type and index.
        - 'type': A string representing the firmware release type (e.g., beta,
          release, etc.).
        - 'version_str': A formatted version string including all components.
    :rtype: dict[str, int | str]
    """
    major       = (flight_sw_version >> 24) & 0xFF
    minor       = (flight_sw_version >> 16) & 0xFF
    patch       = (flight_sw_version >>  8) & 0xFF
    release_num = (flight_sw_version >>  0) & 0xFF

    # Release type is the base value (e.g. 128 = beta 1, 129 = beta 2)
    base_type   = (release_num // 64) * 64
    release_idx = release_num - base_type + 1 # +1 because our index starts with 1 and not with 0
    type_str    = FIRMWARE_VERSION_TYPES.get(base_type, f"unknown(0x{base_type:02X})")

    version_str = f"{major}.{minor}.{patch}-{type_str}"
    if release_idx > 0:
        version_str += f".{release_idx}"  # e.g. 1.2.3-beta.1

    return {
        'major':       major,
        'minor':       minor,
        'patch':       patch,
        'release_num': release_num,
        'type':        type_str,
        'version_str': version_str,
    }


def db_mavlink_reboot_esp32_devices(subnet_mask: str = "192.168.1.0/24",
                                    esp32_broadcast_port: int = 14555,
                                    source_system: int = 255,
                                    target_system: int = 0,
                                    target_component: int = 0,
                                    logger: DBLogger | None = None) -> bool:
    """
    Reboot ESP32 devices by sending the MAVLink reboot command to the subnet broadcast address.

    :param subnet_mask: IPv4 CIDR used to derive the broadcast address.
    :param esp32_broadcast_port: UDP port open on the ESP32 devices.
    :param source_system: MAVLink system ID used by this sender.
    :param target_system: MAVLink target system ID. Use ``0`` for broadcast.
    :param target_component: MAVLink target component ID. Use ``0`` for broadcast.
    :param logger: Optional DBLogger instance. A shared logger is created when omitted.
    :return: ``True`` when the UDP MAVLink command was sent, otherwise ``False``.
        UDP delivery and ESP32 reboot completion cannot be confirmed by this function.
    """
    active_logger = logger or DBLogger()
    try:
        network = ipaddress.ip_network(subnet_mask, strict=False)
        broadcast_address = str(network.broadcast_address)
    except ValueError as e:
        active_logger.log(f"Invalid subnet mask for MAVLink reboot: {e}")
        return False

    os.environ['MAVLINK20'] = '1'
    connection_string = f"udpout:{broadcast_address}:{esp32_broadcast_port}"
    try:
        master = mavutil.mavlink_connection(connection_string, source_system=source_system)
        master.mav.command_long_send(
            target_system,
            target_component,
            mavutil.mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN,
            0,
            0,
            0,
            1,
            0,
            0,
            0,
            0,
        )
        active_logger.log(f"Sent MAVLink reboot command to {broadcast_address}:{esp32_broadcast_port}.")
        close = getattr(master, "close", None)
        if callable(close):
            close()
        return True
    except Exception as e:
        active_logger.log(f"Failed to send MAVLink reboot command to {connection_string}: {e}")
        return False


def db_scan_for_esp32_devices(subnet_mask='192.168.1.0/24', timeout=2, esp32_broadcast_port=14555,
                              local_brcst_port=14550, _beta_4_support=True, *,
                              cancel_event: Event | None = None) -> list:
    """
    Scans the network for ESP32-C3, ESP32-C5, and ESP32-C6 devices.
    Uses UDP broadcast to discover devices and requests AUTOPILOT_VERSION.
    Only lists devices with comp_id=240, vendor_id=0xDB32 and product_id=2.

    :param subnet_mask: CIDR used to derive the broadcast address.
    :param timeout: Duration of the listen window in seconds.
    :param esp32_broadcast_port: Destination UDP port for discovery requests.
    :param local_brcst_port: Local UDP port for replies.
    :param _beta_4_support: Skip vendor and product checks for older firmware.
    :param cancel_event: Optional signal to stop listening before the timeout.
    :return: Device dictionaries collected so far, or an empty list on setup failure.
    """
    if cancel_event is not None and cancel_event.is_set():
        return []
    logger = DBLogger()
    found_devices = []
    try:
        network = ipaddress.ip_network(subnet_mask, strict=False)
        broadcast_address = str(network.broadcast_address)
    except ValueError as e:
        logger.log(f"Invalid subnet mask: {e}")
        return []

    logger.log(f"Scanning network {network} (Broadcast: {broadcast_address}) for ESP32 devices...")

    # Create UDP socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setblocking(False)

    # Bind to an ephemeral port to receive replies
    try:
        sock.bind(('0.0.0.0', local_brcst_port))
    except Exception as e:
        logger.log(f"Error binding socket: {e}")
        sock.close()
        return []

    # Initialize MAVLink instance for encoding/decoding
    os.environ['MAVLINK20'] = '0'
    mav = mavutil.mavlink.MAVLink(file=None, srcSystem=255)

    # 1. Create Heartbeat message to trigger responses
    hb_msg = mav.heartbeat_encode(
        mavutil.mavlink.MAV_TYPE_GCS,
        mavutil.mavlink.MAV_AUTOPILOT_INVALID,
        0, 0, 0
    )
    hb_buf = hb_msg.pack(mav)

    # 2. Create Request Autopilot Version message
    # Target System 0 (Broadcast), Component 0 (Broadcast)
    req_msg = mav.command_long_encode(
        0, 0,
        mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE,
        0,
        148,  # MAVLINK_MSG_ID_AUTOPILOT_VERSION
        0, 0, 0, 0, 0, 0
    )
    req_buf = req_msg.pack(mav)

    # Send to broadcast address
    if cancel_event is not None and cancel_event.is_set():
        sock.close()
        return []
    try:
        sock.sendto(hb_buf, (broadcast_address, esp32_broadcast_port))
        sock.sendto(req_buf, (broadcast_address, esp32_broadcast_port))
    except Exception as e:
        logger.log(f"Error sending broadcast: {e}")
        sock.close()
        return []

    # Listen for responses
    start_time = time.monotonic()
    while time.monotonic() - start_time < timeout and not (cancel_event and cancel_event.is_set()):
        ready = select.select([sock], [], [], 0.1)
        if ready[0]:
            try:
                data, addr = sock.recvfrom(4096)
                msgs = mav.parse_buffer(data)
                if msgs:
                    for msg in msgs:
                        if msg.get_type() != 'AUTOPILOT_VERSION':
                            continue

                        comp_id = msg.get_srcComponent()
                        if comp_id != 240:
                            continue

                        if not _beta_4_support:
                            # Skip this check to be able to detect devices running versions earlier than DLSE BETA5
                            if msg.vendor_id != 0xDB32 or msg.product_id != 2:
                                continue

                        sys_id     = msg.get_srcSystem()
                        device_key = (addr[0], sys_id, comp_id)

                        # Skip if already found
                        if any(d['key'] == device_key for d in found_devices):
                            continue

                        found_devices.append({
                            'key':                device_key,
                            'ip':                 addr[0],
                            'sys_id':             sys_id,
                            'comp_id':            comp_id,
                            'middleware_sw_version': msg.middleware_sw_version, # Build Version
                            'os_sw_version':       msg.os_sw_version, # CHIP_ID
                            'board_version':      msg.board_version,
                            'vendor_id':          msg.vendor_id,
                            'product_id':         msg.product_id,
                            'mac':                msg.uid,
                            'flight_sw_version':  decode_flight_sw_version(msg.flight_sw_version),
                        })

            except Exception as e:
                logger.log(f"Error receiving broadcast: {e}")

    sock.close()

    logger.log(f"\tFound {len(found_devices)} ESP32 (DLSE) device(s).")
    return found_devices
