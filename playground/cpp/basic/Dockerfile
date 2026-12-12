FROM ubuntu:24.04

WORKDIR /app

RUN apt-get update && apt-get install -y \
        git cmake build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY sources /app/sources

RUN cmake -S /app/sources -B /app/build && cmake --build /app/build

# Run command with all options: README.md, "Run with all options"
ENTRYPOINT ["/app/build/listen_server", "-d", "/app/sources/devices_description.json"]
