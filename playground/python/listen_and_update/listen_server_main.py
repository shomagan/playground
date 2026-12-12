import sys
import os
from os import walk
import json
import math
import optparse
import threading
import contextlib
from queue import Queue
from urllib3.util.retry import Retry
from requests.adapters import HTTPAdapter
import time
import pathlib
import logging
import requests
import socket

__description__ = 'listen and update'

DESCRIPTION_FILE_NAME = "devices_description.json"
SCRIPT_PATH = pathlib.Path(__file__).parent.resolve()
UDP_LISTEN_PORT = 65500
UDP_BROADCAST_PORT = 65500
UDP_BROADCAST_REQUEST_MESSAGE = "UDP_REQUEST"
LOG_DIR = "data_log"
HTTP_TIMEOUT_S = (1, 2)    # (connect, read)
HTTP_WRITE_TIMEOUT_S = (1, 2)   # (connect, read)
HTTP_RETRIES = 1
SOCKET_RESTART_DELAY_S = 1.0
DESCRIPTION_ERRORS = (ValueError, KeyError, TypeError, OSError)

CSV_TAIL_BYTES = 1024      # is_time_to_log() reads only this much from the end of a log file
_reported_mismatches = set()   # select_descriptions(): address mismatches already warned about (listener thread only)


class DeviceError(Exception):
    """Base class: talking to a device failed. Catch it to handle both cases below."""


class DeviceOffline(DeviceError):
    """No usable HTTP answer (no connection, timeout, 5xx after retries): its other variables will fail too."""


class BadAnswer(DeviceError):
    """The device answered, but not with a JSON object: only this one variable is affected."""


def main():
    parser = optparse.OptionParser(
        usage="",
        description=__description__
    )
    group = optparse.OptionGroup(parser, "device")
    group.add_option("-d", "--dev_desc", dest="dev_desc", action="store",
                     help="json file with settings", default=DESCRIPTION_FILE_NAME)
    group.add_option("-l", "--logging_level", dest="loglevel", action="store",
                     help="DEBUG, INFO, WARNING, ERROR, CRITICAL", default='INFO')
    parser.add_option_group(group)
    (options, args) = parser.parse_args()
    logging.basicConfig(level=options.loglevel.upper())
    description_dic = {}
    get_description(options.dev_desc, description_dic)
    logging.info(description_dic)
    with contextlib.suppress(FileExistsError):
        os.mkdir(LOG_DIR)
    description_queue = Queue()
    description_queue.put(description_dic)
    stop = threading.Event()
    udp_list_thread = threading.Thread(target=udp_list, args=(description_queue, stop))
    udp_list_thread.start()
    last_time = time.time()
    try:
        with keyboard():
            while True:
                q = get_ch(timeout=0.5)
                if q:
                    logging.debug(q)
                    if q == 'q':
                        logging.info("exit")
                        break
                current_time = time.time()
                if abs(current_time - last_time) >= 5:
                    description_dic_new = {}
                    try:
                        get_description(options.dev_desc, description_dic_new)
                    except DESCRIPTION_ERRORS as e:
                        logging.warning(f"can't reload {options.dev_desc} ({type(e).__name__}: {e}), keep old settings")
                    else:
                        if description_dic_new != description_dic:
                            description_dic = description_dic_new
                            description_queue.put(description_dic)
                    last_time = current_time
    except KeyboardInterrupt:
        logging.info("Ctrl+C, exit")
    finally:
        stop.set()
        udp_list_thread.join()


@contextlib.contextmanager
def udp_socket(port, timeout):
    """Broadcast-enabled UDP socket bound to `port`; closed on exit even if bind() fails."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", port))
        sock.settimeout(timeout)
        yield sock


def udp_list(description_queue, stop):
    '''used as a thread: answers device broadcasts until `stop` is set'''
    packet_number = 0
    description_dic = description_queue.get()
    while not stop.is_set():
        try:
            with udp_socket(UDP_LISTEN_PORT, timeout=0.250) as sock:
                logging.info("start listening")
                while not stop.is_set():
                    if not description_queue.empty():
                        description_dic = description_queue.get()
                    try:
                        data, address = sock.recvfrom(1024)
                    except TimeoutError:
                        sock.sendto(UDP_BROADCAST_REQUEST_MESSAGE.encode(), ('<broadcast>', UDP_BROADCAST_PORT))
                        continue
                    packet_number += 1
                    try:
                        handle_packet(data, address, packet_number, description_dic)
                    except Exception:
                        logging.exception(f"packet from {address} failed")
        except OSError as e:
            logging.error(f"socket error: {e}, restart socket in {SOCKET_RESTART_DELAY_S} s")
            stop.wait(SOCKET_RESTART_DELAY_S)


def handle_packet(data, address, packet_number, description_dic):
    if not data or data == UDP_BROADCAST_REQUEST_MESSAGE.encode():
        return
    logging.debug(f"time - {time.time()}")
    logging.debug(f"Address: {address}, Packet number: {packet_number}")
    logging.debug(f"Data: {data}, Length: {len(data)}")
    text = data.decode(errors="ignore").lstrip()
    try:
        data_json, end = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError as e:
        logging.warning(f"{address[0]}: not a JSON packet ({e}): {text[:80]!r}")
        return
    logging.debug(f"JSON: {data_json}, ignored tail: {len(text) - end} chars")
    if not isinstance(data_json, dict) or "device_name" not in data_json:
        return
    for description in select_descriptions(data_json, description_dic["devices"]):
        logging.debug(f"device_name - {description['device_name']}, mdb_address - {description.get('mdb_address')}")
        try:
            update_vars(str(address[0]), description)
        except DeviceError as e:
            logging.error(f"{description['device_name']} at {address[0]}: {e}")


def select_descriptions(data_json, devices):
    """Return the descriptions that belong to the device which sent `data_json`.

    The answer to UDP_REQUEST has "modbus_address", so it selects exactly one description.
    The plain 1 s broadcast has only "device_name": that is enough only if the name is unique.
    A description without "mdb_address" (e.g. write-only) matches any address, as before.
    """
    same_name = [d for d in devices if d["device_name"] == data_json["device_name"]]
    if "modbus_address" in data_json:
        matched = [d for d in same_name
                   if "mdb_address" not in d or d["mdb_address"] == data_json["modbus_address"]]
        if same_name and not matched:
            in_file = tuple(d["mdb_address"] for d in same_name)   # all have it, or one would match
            key = (data_json["device_name"], data_json["modbus_address"], in_file)
            if key not in _reported_mismatches:
                _reported_mismatches.add(key)
                logging.warning(f"{key[0]}: modbus_address {key[1]} matches no description "
                                f"(mdb_address in the file: {list(in_file)}), device skipped")
        return matched
    if len(same_name) > 1:
        logging.debug(f"{data_json['device_name']}: name is not unique and there is no modbus_address, skip")
        return []
    return same_name


def get_description(description_file_name, description_dic):
    """Find the file under SCRIPT_PATH and load it into description_dic; raise FileNotFoundError if it is missing."""
    for (dirpath, dirnames, filenames) in walk(SCRIPT_PATH):
        if description_file_name in filenames:
            with open(os.path.join(dirpath, description_file_name), "r", encoding="utf-8") as file_description:
                description_dic.update(json.load(file_description))
            for description in description_dic["devices"]:
                description["spaces_num"] = len(description["spaces"])
            return
    raise FileNotFoundError(f"{description_file_name} not found under {SCRIPT_PATH}")


def send_json(address, json_data, *, write=False):
    """Send one get_json.cgi request and return the decoded answer; raise DeviceError on failure.

    write=True: the request changes the device, so it is repeated only after a connect error
    (then it never reached the device). After a read timeout or a 5xx the device may have applied it.
    """
    if write:
        retries = Retry(total=HTTP_RETRIES, read=False)   # read=False: never repeat after the request was sent
        timeout = HTTP_WRITE_TIMEOUT_S
    else:
        retries = Retry(total=HTTP_RETRIES, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])
        timeout = HTTP_TIMEOUT_S
    with requests.Session() as http_session:
        http_session.mount('http://', HTTPAdapter(max_retries=retries))
        logging.debug(json_data)
        try:
            response = http_session.get(f'http://{address}:80/get_json.cgi',
                                        headers={'Json': json_data}, timeout=timeout)
        except requests.RequestException as e:
            raise DeviceOffline(f"no answer from {address}") from e
    try:
        json_data = json.loads(response.content)
    except ValueError as e:     # JSONDecodeError, or UnicodeDecodeError for bytes that are not UTF-8
        raise BadAnswer(f"{address} answered with non-JSON data: {response.content[:80]!r}") from e
    if not isinstance(json_data, dict):
        raise BadAnswer(f"{address} answered with JSON that is not an object: {json_data!r:.80}")
    logging.debug(json_data)
    return json_data


def update_vars(address, description):
    for space in description["spaces"]:
        try:
            update_space(address, description, space)
        except BadAnswer as e:
            logging.error(f"{description['device_name']} at {address}, {space['var_name']}: {e}")


def update_space(address, description, space):
    """Write or log one variable of one device, as `space` in the description file says."""
    if not ("function" in space and "var_name" in space and "value" in space):
        return
    read_request = to_request({"request": "regs", "reg_num": 1, "get_type": "only_value",
                               "name": space["var_name"]})
    if space["function"] == "write":
        result = send_json(address, read_request)
        logging.debug(f"read result - {result}")
        if "value" in result and not same_value(result["value"], space["value"]):
            result = send_json(address, to_request({"request": "regs_set", "reg_num": 1,
                                                    "name": space["var_name"], "value": space["value"]}),
                               write=True)
            logging.debug(f"write result - {result}")
    elif space["function"] == "read":
        file_path = os.path.join(LOG_DIR, f'{description["device_name"]}_{description["mdb_address"]}_{space["var_name"]}.csv')
        if is_time_to_log(file_path, space["interval_sec"]):
            result = send_json(address, read_request)
            logging.debug(f"read result - {result}")
            if "value" in result:
                with open(file_path, "a") as log_file:
                    log_file.write(f"{time.time()}; {result['value']}\n")


def to_request(fields):
    """Request text for the Json header; json.dumps() quotes strings, unlike the old f-strings.
    No spaces: the firmware parser (json.c, json_parse) splits on ':' and ',' and does not skip spaces."""
    return json.dumps(fields, separators=(",", ":"))


def same_value(device_value, file_value):
    """True if the register already has the value from the file: 130 == 130.0 == "130"."""
    try:
        a, b = to_number(device_value), to_number(file_value)
    except (TypeError, ValueError):     # not numbers (text, arrays): compare as they are
        return device_value == file_value
    if isinstance(a, int) and isinstance(b, int):
        return a == b                   # integer registers: exact, also for u64 (no float rounding)
    # A float is involved. float32 keeps about 7 significant digits (rel_tol), and the firmware
    # prints floats with %f, 6 digits after the point (abs_tol).
    return math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-6)


def to_number(value):
    """130, 130.0 and "130" -> int 130; 0.5 and "0.5" -> float 0.5; raise TypeError/ValueError if not a number."""
    if isinstance(value, str):
        try:
            return int(value)           # exact, even for "18446744073709551615"
        except ValueError:
            value = float(value)        # "0.5", "130.0"; "on" raises ValueError
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, (int, float)):
        return value
    raise TypeError(f"not a number: {value!r}")


def read_last_line(file_path):
    """Return the last line of a file ("" if it is empty), reading only its last CSV_TAIL_BYTES."""
    with open(file_path, "rb") as log_file:
        size = log_file.seek(0, os.SEEK_END)     # like fseek + ftell in C
        log_file.seek(max(0, size - CSV_TAIL_BYTES))
        lines = log_file.read().splitlines()
    return lines[-1].decode(errors="ignore") if lines else ""


def is_time_to_log(file_path, interval_sec):
    """True if the log file is missing or empty, or its last record is older than interval_sec."""
    try:
        last_line = read_last_line(file_path)
    except FileNotFoundError:
        return True
    if not last_line:
        return True
    try:
        last_time = float(last_line.split(';')[0])
    except ValueError:
        # Damaged last record (e.g. power cut during a write): log now, the new record becomes the last one.
        logging.warning(f"{file_path}: bad last record {last_line!r}, log now")
        return True
    logging.debug(f"last_time - {last_time}")
    return abs(time.time() - last_time) > interval_sec


# Like #ifdef _WIN32 in C: only one branch is defined, and pyright understands sys.platform checks.
if sys.platform == "win32":
    import msvcrt

    @contextlib.contextmanager
    def keyboard():
        """The Windows console needs no setup: msvcrt reads single keys directly."""
        yield

    def get_ch(timeout):
        """Wait up to `timeout` s for one key press; return it as str, or "" if there was none."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                return msvcrt.getwch()      # getwch() returns str; getch() would return bytes
            time.sleep(0.05)
        return ""
else:
    import termios
    import tty
    from select import select

    def has_keyboard():
        """True if stdin is a terminal and we are its foreground job.
        A job started with `&` still has the terminal as stdin, but touching it would stop
        the process with SIGTTOU/SIGTTIN, so it must not use the keyboard."""
        if not sys.stdin.isatty():      # systemd, nohup, `< /dev/null`: no terminal at all
            return False
        return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()

    @contextlib.contextmanager
    def keyboard():
        """cbreak mode for the whole loop: keys come one by one, without Enter and without echo.
        Unlike raw mode, Ctrl+C still raises KeyboardInterrupt and log lines still start at column 0."""
        if not has_keyboard():
            yield
            return
        fd = sys.stdin.fileno()
        old_setting = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd, termios.TCSANOW)    # TCSANOW: switch at once, keep keys already typed
            yield
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_setting)

    def get_ch(timeout):
        """Wait up to `timeout` s for one key press; return it as str, or "" if there was none."""
        if not has_keyboard():
            time.sleep(timeout)         # no keyboard: only Ctrl+C / SIGINT (`kill -INT`) stops the server
            return ""
        fd = sys.stdin.fileno()
        ready, _, _ = select([fd], [], [], timeout)
        # os.read() has no Python-side buffer, so the next select() still sees every key typed.
        return os.read(fd, 1).decode(errors="ignore") if ready else ""


if __name__ == "__main__":
    main()
