// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import java.lang.reflect.Method;
import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import jakarta.annotation.PreDestroy;
import org.springframework.stereotype.Service;

/**
 * Generates controllable JVM load: retained heap, garbage churn, a slow leak,
 * off-heap memory and CPU burn. All state is thread-safe.
 */
@Service
public class LoadService {

    static final long MB = 1024L * 1024L;

    private final LoadProperties props;

    private final Object retainLock = new Object();
    private List<byte[]> retained = new ArrayList<>();
    private final AtomicLong retainedBytes = new AtomicLong();
    private final AtomicLong retainedObjects = new AtomicLong();

    private static final int CHURN_CHUNK_BYTES = 16 * 1024;

    private final ExecutorService workers = Executors.newCachedThreadPool(runnable -> {
        Thread t = new Thread(runnable, "load-worker");
        t.setDaemon(true);
        return t;
    });
    private final ScheduledExecutorService scheduler = Executors.newSingleThreadScheduledExecutor(runnable -> {
        Thread t = new Thread(runnable, "load-leak");
        t.setDaemon(true);
        return t;
    });
    private volatile boolean stopped;

    private final Object nativeLock = new Object();
    private List<ByteBuffer> nativeBuffers = new ArrayList<>();
    private final AtomicLong nativeBytes = new AtomicLong();

    private final AtomicBoolean cpuActive = new AtomicBoolean();
    private final AtomicInteger cpuThreadsRunning = new AtomicInteger();

    private static final int LEAK_OBJECT_BYTES = 1024;
    private final Object leakLock = new Object();
    private List<byte[]> leaked = new ArrayList<>();
    private final AtomicLong leakedBytes = new AtomicLong();
    private ScheduledFuture<?> leakTask; // guarded by leakLock
    private volatile boolean leakActive;

    private final AtomicBoolean churnActive = new AtomicBoolean();
    private final AtomicLong churnedBytes = new AtomicLong();
    // Written (never read) so the JIT cannot eliminate the churn allocations as dead code.
    @SuppressWarnings("unused")
    private volatile Object churnSink;

    public LoadService(LoadProperties props) {
        this.props = props;
    }

    /** Stops background work. Called on application shutdown and by tests. */
    @PreDestroy
    public void shutdown() {
        stopped = true;
        stopLeak();
        scheduler.shutdownNow();
        workers.shutdownNow();
    }

    public LoadStatus churn(long mbPerSec, long seconds) {
        requireRange("mbPerSec", mbPerSec, 1, props.maxChurnMbPerSec());
        requireRange("seconds", seconds, 1, props.maxSeconds());
        if (!churnActive.compareAndSet(false, true)) {
            throw new IllegalStateException("a churn is already running");
        }
        workers.execute(() -> runChurn(mbPerSec, seconds));
        return status();
    }

    /** Allocates short-lived garbage at the requested rate; nothing is retained. */
    private void runChurn(long mbPerSec, long seconds) {
        long startNanos = System.nanoTime();
        long deadlineNanos = startNanos + seconds * 1_000_000_000L;
        long allocated = 0;
        try {
            while (!stopped) {
                long now = System.nanoTime();
                if (now >= deadlineNanos) {
                    break;
                }
                long target = (long) ((now - startNanos) / 1e9 * mbPerSec * MB);
                while (allocated < target) {
                    churnSink = new byte[CHURN_CHUNK_BYTES];
                    allocated += CHURN_CHUNK_BYTES;
                    churnedBytes.addAndGet(CHURN_CHUNK_BYTES);
                }
                Thread.sleep(5);
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } finally {
            churnSink = null;
            churnActive.set(false);
        }
    }

    public LoadStatus startLeak(long mbPerMin) {
        requireRange("mbPerMin", mbPerMin, 1, props.maxLeakMbPerMin());
        synchronized (leakLock) {
            cancelLeakTask();
            double bytesPerNano = mbPerMin * (double) MB / 60e9;
            long[] lastTick = {System.nanoTime()};
            double[] carry = {0};
            leakActive = true;
            leakTask = scheduler.scheduleWithFixedDelay(() -> {
                synchronized (leakLock) {
                    if (!leakActive) {
                        return;
                    }
                    long now = System.nanoTime();
                    carry[0] += (now - lastTick[0]) * bytesPerNano;
                    lastTick[0] = now;
                    int objects = (int) (carry[0] / LEAK_OBJECT_BYTES);
                    carry[0] -= (double) objects * LEAK_OBJECT_BYTES;
                    for (int i = 0; i < objects; i++) {
                        leaked.add(new byte[LEAK_OBJECT_BYTES]);
                    }
                    leakedBytes.addAndGet((long) objects * LEAK_OBJECT_BYTES);
                }
            }, props.leakTickMillis(), props.leakTickMillis(), TimeUnit.MILLISECONDS);
        }
        return status();
    }

    private void cancelLeakTask() {
        leakActive = false;
        if (leakTask != null) {
            leakTask.cancel(false);
            leakTask = null;
        }
    }

    public LoadStatus stopLeak() {
        synchronized (leakLock) {
            cancelLeakTask();
        }
        return status();
    }

    public LoadStatus allocateNative(long mb) {
        requireRange("mb", mb, 1, props.maxNativeMb());
        synchronized (nativeLock) {
            long total = nativeBytes.get() + mb * MB;
            if (total > props.maxNativeMb() * MB) {
                throw new IllegalArgumentException("allocating " + mb + " MiB more would exceed the native cap of "
                        + props.maxNativeMb() + " MiB (currently allocated: " + nativeBytes.get() / MB + " MiB)");
            }
            List<ByteBuffer> batch = new ArrayList<>();
            try {
                for (long i = 0; i < mb; i++) {
                    // allocateDirect zero-fills, so the pages are resident and count towards the RSS.
                    batch.add(ByteBuffer.allocateDirect((int) MB));
                }
            } catch (Throwable t) {
                batch.forEach(LoadService::freeDirect);
                throw t;
            }
            nativeBuffers.addAll(batch);
            nativeBytes.set(total);
        }
        return status();
    }

    private static final Method INVOKE_CLEANER = lookupInvokeCleaner();
    private static final Object UNSAFE = lookupUnsafe();

    private static Object lookupUnsafe() {
        try {
            var field = Class.forName("sun.misc.Unsafe").getDeclaredField("theUnsafe");
            field.setAccessible(true);
            return field.get(null);
        } catch (ReflectiveOperationException | RuntimeException e) {
            return null;
        }
    }

    private static Method lookupInvokeCleaner() {
        try {
            return Class.forName("sun.misc.Unsafe").getMethod("invokeCleaner", ByteBuffer.class);
        } catch (ReflectiveOperationException e) {
            return null;
        }
    }

    /** Frees a direct buffer right away instead of waiting for the GC to run its Cleaner. */
    private static void freeDirect(ByteBuffer buffer) {
        if (UNSAFE == null || INVOKE_CLEANER == null) {
            return; // falls back to the Cleaner after the next GC
        }
        try {
            INVOKE_CLEANER.invoke(UNSAFE, buffer);
        } catch (ReflectiveOperationException e) {
            // best effort; the Cleaner still frees it eventually
        }
    }

    public LoadStatus burnCpu(int cores, long seconds) {
        requireRange("cores", cores, 1, props.maxCpuCores());
        requireRange("seconds", seconds, 1, props.maxSeconds());
        if (!cpuActive.compareAndSet(false, true)) {
            throw new IllegalStateException("a CPU burn is already running");
        }
        cpuThreadsRunning.set(cores);
        long deadlineNanos = System.nanoTime() + seconds * 1_000_000_000L;
        for (int i = 0; i < cores; i++) {
            workers.execute(() -> spinUntil(deadlineNanos));
        }
        return status();
    }

    private void spinUntil(long deadlineNanos) {
        try {
            long x = 1;
            while (!stopped && System.nanoTime() < deadlineNanos) {
                for (int i = 0; i < 100_000; i++) {
                    x = x * 6364136223846793005L + 1442695040888963407L;
                }
            }
            cpuSink = x;
        } finally {
            if (cpuThreadsRunning.decrementAndGet() == 0) {
                cpuActive.set(false);
            }
        }
    }

    @SuppressWarnings("unused")
    private volatile long cpuSink;

    public LoadStatus status() {
        Runtime rt = Runtime.getRuntime();
        return new LoadStatus(
                retainedBytes.get(),
                retainedObjects.get(),
                leakedBytes.get(),
                leakActive,
                churnedBytes.get(),
                churnActive.get(),
                nativeBytes.get(),
                cpuActive.get(),
                rt.totalMemory() - rt.freeMemory(),
                rt.maxMemory());
    }

    /** Retains {@code mb} MiB as small byte arrays of {@code objectKb} KiB each. */
    public LoadStatus retain(long mb, int objectKb) {
        requireRange("mb", mb, 1, props.maxRetainMb());
        requireRange("objectKb", objectKb, 1, props.maxObjectKb());
        int objectBytes = objectKb * 1024;
        long objects = mb * MB / objectBytes;
        long bytes = objects * objectBytes;
        reserveRetained(bytes);
        List<byte[]> batch = new ArrayList<>((int) Math.min(objects, 1 << 20));
        try {
            for (long i = 0; i < objects; i++) {
                batch.add(new byte[objectBytes]);
            }
        } catch (Throwable t) {
            retainedBytes.addAndGet(-bytes);
            throw t;
        }
        synchronized (retainLock) {
            retained.addAll(batch);
        }
        retainedObjects.addAndGet(objects);
        return status();
    }

    /** Atomically checks the cumulative cap and books the bytes about to be allocated. */
    private void reserveRetained(long bytes) {
        synchronized (retainLock) {
            long total = retainedBytes.get() + bytes;
            if (total > props.maxRetainMb() * MB) {
                throw new IllegalArgumentException("retaining " + bytes / MB + " MiB more would exceed the cap of "
                        + props.maxRetainMb() + " MiB (currently retained: " + retainedBytes.get() / MB + " MiB)");
            }
            retainedBytes.set(total);
        }
    }

    static void requireRange(String name, long value, long min, long max) {
        if (value < min || value > max) {
            throw new IllegalArgumentException(name + " must be between " + min + " and " + max + " but was " + value);
        }
    }

    /** Drops every retained reference so the GC can reclaim it. */
    public LoadStatus release() {
        synchronized (retainLock) {
            retained = new ArrayList<>();
            retainedBytes.set(0);
            retainedObjects.set(0);
        }
        synchronized (nativeLock) {
            nativeBuffers.forEach(LoadService::freeDirect);
            nativeBuffers = new ArrayList<>();
            nativeBytes.set(0);
        }
        synchronized (leakLock) {
            leaked = new ArrayList<>();
            leakedBytes.set(0);
        }
        return status();
    }
}
