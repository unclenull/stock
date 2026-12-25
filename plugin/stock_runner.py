import os
import io
import sys
import json
import time
import traceback
import atexit
from datetime import datetime
import random
from curl_cffi import requests
from curl_cffi.requests.exceptions import Timeout, RequestException
import errno
from windows_toasts import Toast, WindowsToaster, ToastDisplayImage

from servers import Servers, NAME_PLACEHOLDER

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

folder = os.path.expanduser("~/.stock")
configFile = f"{folder}/cfg/stock.cfg.json"
dataFile = f"{folder}/stock.dat.json"
dataLockFile = f"{folder}/stock.dat.lock"
pidFile = f"{folder}/stock.runner.pid"
logFile = f"{folder}/stock.log"
ONCE_MODE = len(sys.argv) > 1
DEBUG = bool(os.environ.get("STOCK_DEBUG"))

Pid = os.getpid()

Cfg_reading = False
Cfg_ts = None
Config = {}
Rests = []
OneObserver = None
Notified = []
JsonData = None
FirstRun = True
Server = None
Names = None
ContiguousRetry = 0


def truncate_if_large(file_path, max_size=2 * 1024 * 1024, keep_lines=100):
    if not os.path.exists(file_path):
        return
    if os.path.getsize(file_path) < max_size:
        return
    with open(file_path, "r+", encoding="utf-8") as f:
        # Seek to the end of the file and read the last part
        f.seek(0, os.SEEK_END)
        end_pos = f.tell()
        buffer_size = 1024
        lines = []
        current_pos = max(end_pos - buffer_size, 0)

        while len(lines) < keep_lines and current_pos != 0:
            f.seek(current_pos, os.SEEK_SET)
            chunk = f.read(buffer_size)
            new_lines = chunk.splitlines()
            lines = new_lines + lines
            current_pos = max(current_pos - buffer_size, 0)

        # Keep only the last `keep_lines` lines
        lines = lines[-keep_lines:]

        # Truncate and write the last lines
        f.seek(0, os.SEEK_SET)
        f.truncate()
        f.writelines(line + "\n" for line in lines)


def log(msg):
    LogFileHandle.write(
        f"{datetime.now().strftime('%m-%d %H:%M:%S')}({time.time()})[{Pid}]: {msg}\n"
    )
    LogFileHandle.flush()


def global_exception_handler(exctype, value, tb):
    # import pdb; pdb.set_trace()
    error = traceback.format_exception(exctype, value, tb)
    if Server:
        error = f"<{Server['headers']['Referer']}>\n{error}"
    log(error)
    if exctype != KeyboardInterrupt:
        toast(error)
    if OneObserver:
        OneObserver.stop()
        OneObserver.join()

    sys.__excepthook__(exctype, value, tb)


def cleanup():
    LogFileHandle.close()
    try:
        with open(pidFile, "r", encoding="utf-8") as f:
            if f.read().strip() != str(Pid):
                return  # another runner already owns the pid file
        os.remove(pidFile)
    except Exception:
        pass


def readConfig():
    global Cfg_reading, Cfg_ts, Config, Rests, Notified, JsonData, Names, FirstRun
    Cfg_reading = True

    with open(configFile, "r", encoding="utf-8") as f:
        try:
            Config = json.load(f)
        except Exception:
            log(traceback.format_exc())
            return

    if len(Config["threshold"]["indices"]) != len(Config["indices"]):
        log("Indices and thresholds mismatch.")
        return

    if len(Config["indices"]):
        for server in Servers:
            server["codes"] = [
                server["code_converter"](i, True) for i in Config["indices"]
            ]
    else:
        log("No indices configured.")
        return

    if len(Config["codes"]):
        for server in Servers:
            server["codes"] += [server["code_converter"](i) for i in Config["codes"]]
            server["codes_str"] = ",".join(server["codes"])
    else:
        log("No codes configured.")

    if not len(Servers[0]["codes"]):
        raise Exception("No indices and codes configured.")

    Rests = Config["rest_dates"]
    if JsonData:  # Config changed on the fly
        FirstRun = True
        Names = None
        Notified.clear()

    Cfg_ts = os.path.getmtime(configFile)
    Cfg_reading = False
    return True


def chooseServer(test_server_index, price_mode):
    global FirstRun, Server
    if test_server_index is not None:
        Server = Servers[test_server_index]
    else:
        if FirstRun:
            FirstRun = False
            Server = Servers[0]  # The first one returns full data
        else:
            if price_mode:
                servers = [
                    item for item in Servers if item["has_price"]
                ]  # Custom condition
            else:
                servers = Servers
            Server = random.choice(servers)


# last_ts = round(time.time() * 1000)
def retrieveStockData():
    # global last_ts
    global FirstRun, Server
    test_server_index = None
    price_mode = None
    if ONCE_MODE:
        if sys.argv[1].isdigit():
            test_server_index = int(sys.argv[1])
        else:
            price_mode = True

    chooseServer(test_server_index, price_mode)

    # import pdb; pdb.set_trace()
    url = Server["url_formatter"](Server["codes_str"])
    try:
        start_ts = round(time.time() * 1000)
        if test_server_index is not None:
            log(f"Retrieve from ({start_ts}): {url}")
        rsp = requests.get(
            url,
            proxies={"http": None, "https": None},
            timeout=Config["delay"],
            headers=Server["headers"],
            impersonate="chrome"
        )
        # this_ts = round(time.time() * 1000)
        # log(f'roundtrip ({this_ts}): {this_ts - start_ts}, between: {this_ts - last_ts}')
        # last_ts = this_ts
        # log(rsp.text)
        if rsp.status_code != 200:
            log(f"Failed to retrieve from ({url}): {rsp.status_code}")
            return str(rsp.status_code)
    except Timeout:
        msg = f"Request to {url} timed out ({round(time.time() * 1000) - start_ts})."
        log(msg)
        return msg
    except RequestException as er:
        log(f"Failed to retrieve from {url}: {repr(er)}")
        return repr(er)

    try:
        data = Server["rsp_parser"](rsp, Server, price_mode)
        if Server["has_price"]:
            for i, (name, _) in enumerate(data):
                data[i][0] = name[0:2].replace(" ", "")
        if DEBUG:
            log(f"Fetch ok in {round(time.time() * 1000) - start_ts} ms")
        # import pdb; pdb.set_trace()
        # log(f"Parsed: {json.dumps(data)}")
        return data
    except Exception as er:
        # import pdb; pdb.set_trace()
        log(f"Failed to parse response from {url}: {repr(er)}")
        return repr(er)


def checkNotify(data):
    txts = []
    up = False
    down = False
    for i, (name, value) in enumerate(data):
        if value is None:  # ???????
            url = Server["url_formatter"](Server["codes_str"])
            error = f"{name} has no value:\n{url}\n{str(data)}"
            error = f"<{Server['headers']['Referer']}>\n{error}"
            toast(error)
            log(error)
            continue
        if i in Notified:
            continue
        if type(value) is str:  # '-'
            continue

        if i < len(Config["indices"]):
            threshold = Config["threshold"]["indices"][i]
        elif value > 0:
            threshold = Config["threshold"]["up"]
        else:
            threshold = Config["threshold"]["down"]

        if value > 0 and value >= threshold:
            up = True
            txts.append(f"{name}: {value}")
            Notified.append(i)
        elif value <= 0 and value <= -threshold:
            down = True
            txts.append(f"{name}: {value}")
            Notified.append(i)

    if len(txts):
        if up and down:
            img = "updown"
        elif up:
            img = "up"
        elif down:
            img = "down"
        script_dir = os.path.dirname(os.path.abspath(__file__))
        img = os.path.join(script_dir, img + ".png")
        toast(txts, img)


def toast(txts, img=None):
    # import pdb; pdb.set_trace()
    if type(txts) is str:
        txts = (txts,)
    toaster = WindowsToaster("Stock Runner")
    newToast = Toast()
    newToast.text_fields = txts
    # newToast.scenario = ToastScenario.IncomingCall
    if img:
        newToast.AddImage(ToastDisplayImage.fromPath(img))
    toaster.show_toast(newToast)


def inRest():
    today = datetime.now()
    weekday = today.isoweekday()
    key = today.strftime("%Y-%m-%d")
    return weekday > 5 or key in Rests


def delDataLockFile():
    if os.path.exists(dataLockFile):
        try:
            os.remove(dataLockFile)
        except Exception as e:
            log(f"Runner sync failed.\n Error: {e}")
        # except PermissionError as e:
        #     if e.errno == errno.EACCES and "used by another process" in str(e):
        #         log(f"Runner sync failed.\n Error: {e}")


truncate_if_large(logFile)
LogFileHandle = open(logFile, "a", encoding="utf-8")
log("Stock runner starting")

if not readConfig():
    exit(1)

if ONCE_MODE:
    FirstRun = False
    log = print
    print(retrieveStockData())
    exit(0)

sys.excepthook = global_exception_handler
atexit.register(cleanup)

if inRest():
    needRead = True

    if os.path.exists(dataFile) and os.path.getsize(dataFile) > 0:
        needRead = datetime.fromtimestamp(os.path.getmtime(dataFile)).date() != datetime.now().date()

    if needRead:
        delDataLockFile()
        retry = 3
        while retry:
            retry -= 1
            prices = retrieveStockData()
            if type(prices) is list:
                break
        with open(dataLockFile, "w", encoding="utf-8") as fLock, open(
            dataFile, "w", encoding="utf-8"
        ) as fData:
            fData.write(json.dumps({"prices": prices}, ensure_ascii=False))
            # log("Data updated.")
    log("Rest day, exit.")
    sys.exit(0)

# 1 minute buffer in case consumers wake at this minute
time_start1 = datetime.strptime("9:15", "%H:%M").time()
time_end1 = datetime.strptime("11:31", "%H:%M").time()
time_start2 = datetime.strptime("13:00", "%H:%M").time()
time_end2 = datetime.strptime("15:01", "%H:%M").time()

Data = {}
if os.path.exists(dataFile):
    with open(dataFile, "r", encoding="utf-8") as fData:
        dataStr = fData.read()
        if dataStr:
            Data = json.loads(dataStr)
    data_modified_date = datetime.fromtimestamp(os.path.getmtime(dataFile)).date()
else:
    data_modified_date = 0

delDataLockFile()

fLock = open(dataLockFile, "w", encoding="utf-8")
fLock.write(" ")
fLock.flush()  # in-flight signal covers the data truncation below

with open(dataFile, "w", encoding="utf-8") as fData:  # data cleared
    # log(f'Data opened')
    time.sleep(1)  # getftime in vim returns seconds
    with fLock:  # already open & written: the lock is active during boot
        if data_modified_date == datetime.now().date() and "notified" in Data:
            Notified = Data["notified"]
            log(f"Restored {len(Notified)} notified indices from today's data")
        JsonData = {"notified": Notified}
        lastReadDate = datetime.now().date()
        while True:
            if Cfg_reading:
                time.sleep(1)
                continue

            if os.path.getmtime(configFile) > Cfg_ts:
                log("cfg updated")
                readConfig()

            prices = retrieveStockData()

            market_time = False
            if inRest():
                log("Rest day, exit. (wake from sleep)")
            else:
                now = datetime.now().time()
                if (
                    now >= time_start1
                    and now <= time_end1
                    or now >= time_start2
                    and now <= time_end2
                ):
                    market_time = True
            if DEBUG:
                log(f"Cycle: server={Server['headers']['Referer']}, market={market_time}, prices={'ok' if type(prices) is list else repr(prices)[:60]}")

            if type(prices) is list:
                ContiguousRetry = 0

                if Names is None:
                    Names = [n for (n, _) in prices]
                elif prices[0][0] == NAME_PLACEHOLDER:
                    for i, (name, value) in enumerate(prices):
                        prices[i][0] = Names[i]

                if lastReadDate != datetime.now().date():  # The next day starts
                    Notified.clear()
                elif market_time:
                    checkNotify(prices)

            JsonData["prices"] = prices

            fLock.write(" ")
            fLock.flush()

            fData.seek(0)
            fData.write(json.dumps(JsonData, ensure_ascii=False))
            fData.truncate()
            fData.flush()
            if DEBUG:
                delta = os.stat(dataLockFile).st_mtime_ns - os.stat(dataFile).st_mtime_ns
                log(f"Write ok: lock-data delta {delta} ns")
            if type(prices) is str:
                if ContiguousRetry < 3:
                    ContiguousRetry += 1
                    log(f'Retry {ContiguousRetry}: {repr(prices)[:80]}')
                    continue

            if market_time:
                time.sleep(random.randint(Config["delay"] - 2, Config["delay"]))
            else:
                log("Market inactive, exit.")
                break
