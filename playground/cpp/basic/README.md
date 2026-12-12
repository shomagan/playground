# listen_server

UDP broadcast listener that discovers devices on the LAN and reads/writes their
registers over HTTP, based on `sources/devices_description.json`.

## Build the image

```sh
docker build -t listen_server .
```

## Run

UDP broadcast discovery (port 65500) needs the container on the host's network,
so `--network host` is required (Linux only):

```sh
docker run -d --network host --name listen_server listen_server
```

## Run with all options

Run from this folder (`cpp/basic`). Rebuild after every `git pull`: an old image has the old code.

```sh
sudo docker stop listen_server; sudo docker rm listen_server
sudo docker build -t listen_server .
mkdir -p data_log
sudo docker run -d --network host --name listen_server \
  --restart unless-stopped \
  -v /etc/localtime:/etc/localtime:ro \
  -v $(pwd)/sources/devices_description.json:/app/sources/devices_description.json:ro \
  -v $(pwd)/data_log:/app/data_log \
  listen_server -d /app/sources/devices_description.json -l INFO
```

| Option | Why |
|---|---|
| `--network host` | UDP broadcast discovery on port 65500 |
| `--restart unless-stopped` | starts again after a Pi reboot |
| `-v /etc/localtime:...` | schedule uses the Pi's local time, not UTC |
| `-v .../devices_description.json:...` | edit `sources/devices_description.json` on the Pi, no rebuild: re-read every 5 s |
| `-v .../data_log:...` | CSV logs on the Pi |
| `-l INFO` | `DEBUG` also shows every HTTP request and answer |

Check that it works:

```sh
sudo docker exec listen_server date                                  # Pi's local time, not UTC
sudo docker exec listen_server cat /app/sources/devices_description.json | head   # your file
sudo docker logs -f listen_server                                    # "write <ip> test_pwm_value: ... -> ..." at each schedule point
tail -f data_log/sofi_plc_14_test_pwm_value.csv
```

## View logs

```sh
docker logs -f listen_server
```

## Stop

The app handles `SIGTERM` and shuts down cleanly:

```sh
docker stop listen_server
```

## Remove the container

```sh
docker rm listen_server
```

## Persist logged data

Register reads are logged as CSV files under `/app/data_log` inside the
container, one file per `device_name_mdbaddress_varname.csv`.

To have the CSVs land directly on the host (recommended — no copying needed):

```sh
docker run -d --network host --name listen_server \
  -v $(pwd)/data_log:/app/data_log \
  listen_server
```
!!!!!!!!!!!!!!!!!!!!!!!!!!!!
```sh
sudo systemctl enable docker
```
```sh
docker update --restart unless-stopped listen_server
```

Or, if using a named volume to keep data across restarts without a host path:

```sh
docker run -d --network host --name listen_server \
  --restart unless-stopped \
  -v ~/sources/playground/playground/cpp/basic/data_log:/app/data_log \
  listen_server
```

Pull the CSVs out of a named volume (or any running/stopped container) with:

```sh
docker cp listen_server:/app/data_log ./data_log
```

## Options

The binary accepts:

- `-d <path>` — device description JSON (defaults to `devices_description.json`
  in the working directory; the image's `CMD` points this at
  `/app/sources/devices_description.json`)
- `-l <level>` — log level: `DEBUG`, `INFO` (default), `WARNING`, `ERROR`

To override, pass them after the image name:

```sh
docker run -d --network host --name listen_server \
  listen_server -d /app/sources/devices_description.json -l DEBUG
```

## Use your own device description

Mount a custom description file over the default:

```sh
docker run -d --network host --name listen_server \
  -v /path/to/your_devices.json:/app/sources/devices_description.json:ro \
  listen_server
```

The app polls this file every 5 seconds and picks up changes without a restart.

## Local time

The schedule uses the container's local time, which is UTC by default. Mount the host's zone and check:

```sh
docker run -d --network host --name listen_server \
  -v /etc/localtime:/etc/localtime:ro \
  listen_server
docker exec listen_server date
```

## Time schedule for writes

The value from the most recent point is in force. Days: `mon tue wed thu fri sat sun`, `*` = every day (default).

```jsonc
{
  "var_name": "morse_unit_time_ms",
  "function": "write",
  "schedule": [
    {"at": "07:00", "days": "mon-fri", "value": 100},  // Mon 07:00 -> 100, Mon 06:59 -> 200 (from Sun 22:00)
    {"at": "09:00", "days": "sat,sun", "value": 110},  // Sat 10:00 -> 110, Sat 08:00 -> 200 (from Fri 22:00)
    {"at": "22:00",                    "value": 200},  // every day
    {"at": "22:00", "days": "sat",     "value": 50}    // Sat 22:30 -> 50: same time, later in the list wins
  ]
}
```

```jsonc
"days": "mon,wed-fri"   // OK
"days": "Sat, Sun"      // OK, case and spaces are ignored
"days": "fri-sun,mon"   // OK; "fri-mon" is an error, ranges don't wrap
"days": "monday"        // error, also "" and ["sat"]
"at":   "07:05"         // OK; "7:05", "7:5", "24:00" are errors
```

A bad file is rejected with the device and variable in the log, e.g.
`morse_4_morse_unit_time_ms: schedule: bad "at": "7:5", expected "HH:MM" like "07:05"`.
On reload the last good file is kept; at startup the app exits.
