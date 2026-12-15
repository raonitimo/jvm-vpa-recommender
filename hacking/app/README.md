# jvm-vpa-demo-app

A small Spring Boot 3 (Java 21, Maven) application used as the test subject for
the GC-based VPA recommender. It exposes JVM metrics through Micrometer and a
set of HTTP endpoints that create controlled memory, GC and CPU pressure.

It is a lab tool: never expose it outside a test cluster.

## Metrics

`GET /actuator/prometheus` (port 8080) serves, among others:

- `jvm_gc_pause_seconds_sum` / `_count` (split by `gc`, `action`, `cause`: sum
  the series before computing a rate)
- `jvm_gc_live_data_size_bytes`, `jvm_gc_max_data_size_bytes` (appear after the
  first collection)
- `jvm_memory_used_bytes{area}`, `jvm_buffer_memory_used_bytes{id="direct"}`

Health probes: `/actuator/health/liveness` and `/actuator/health/readiness`.

## Load endpoints

All are `POST` except `status`, and return the resulting status as JSON.
Invalid parameters give HTTP 400 with `{"error": "..."}`; starting a churn or
CPU burn while one is running gives HTTP 409.

| Endpoint | Effect |
|---|---|
| `/load/retain?mb=&objectKb=1` | Retain `mb` MiB as small `byte[]` objects of `objectKb` KiB (default 1, so they never become G1 humongous objects). Cumulative, capped. |
| `/load/churn?mbPerSec=&seconds=30` | Allocate short-lived garbage in the background at the given rate; nothing is retained. |
| `/load/release` | Drop all retained and leaked objects and free all off-heap buffers immediately (direct buffers are freed eagerly, not at the next GC). Does not stop a running leak. |
| `/load/leak?mbPerMin=` | Start a background leak (1 KiB objects) at the given rate. Calling it again changes the rate. |
| `/load/leak/stop` | Stop the leak; already leaked memory stays until `release`. |
| `/load/native?mb=` | Allocate off-heap memory (`ByteBuffer.allocateDirect`, 1 MiB buffers, zero-filled so it counts towards RSS). Cumulative, capped. |
| `/load/cpu?cores=1&seconds=30` | Spin `cores` threads for `seconds`. |
| `GET /load/status` | Retained / leaked / native bytes, churn and CPU activity, heap used and max. |

### Guard rails

Caps come from `application.properties` and can be overridden with
environment variables (`LOAD_MAX_RETAIN_MB`, `LOAD_MAX_NATIVE_MB`,
`LOAD_MAX_CHURN_MB_PER_SEC`, `LOAD_MAX_SECONDS`, `LOAD_MAX_LEAK_MB_PER_MIN`,
`LOAD_MAX_CPU_CORES`, `LOAD_MAX_OBJECT_KB`). Defaults: 4096 MiB retained,
4096 MiB native, 2048 MiB/s churn, 3600 s, 6000 MiB/min leak, 8 cores,
256 KiB objects.

Retaining close to the heap limit is allowed on purpose (that is the test); the
JVM may then fail with `OutOfMemoryError`. Run it with
`-XX:+ExitOnOutOfMemoryError` so the pod restarts. For the off-heap scenario
set `-XX:MaxDirectMemorySize` above the container headroom, otherwise the JVM
throws `OutOfMemoryError` before the kernel can OOMKill the container.

## Run

```sh
mvn package            # runs the tests, builds target/app.jar
JAVA_TOOL_OPTIONS="-XX:+UseG1GC -Xmx512m -Xms512m" java -jar target/app.jar
curl -X POST 'localhost:8080/load/retain?mb=64'
curl localhost:8080/load/status
curl -s localhost:8080/actuator/prometheus | grep jvm_gc_
```

Container image (no JVM memory flags are baked in; they come from
`JAVA_TOOL_OPTIONS`):

```sh
docker build -t jvm-vpa-demo-app:dev hacking/app/   # from the repository root
docker run --rm -p 8080:8080 \
  -e JAVA_TOOL_OPTIONS="-XX:+UseG1GC -XX:MaxRAMPercentage=70" -m 512m jvm-vpa-demo-app:dev
```

## Test

```sh
mvn test
```

`LoadService` is covered by unit tests (retain, release, churn, leak, native,
CPU, validation, status); the controllers by thin MockMvc tests; one Spring
context test checks the Prometheus endpoint. The tests need a JDK 21+ and use
real allocations, so give them a few hundred MiB of heap. The suite takes about
15 seconds because the leak, churn and CPU tests observe real time.
