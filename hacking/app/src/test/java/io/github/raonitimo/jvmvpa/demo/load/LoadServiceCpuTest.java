// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.awaitility.Awaitility.await;

import com.sun.management.OperatingSystemMXBean;
import java.lang.management.ManagementFactory;
import java.time.Duration;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class LoadServiceCpuTest {

    private LoadService service;

    @BeforeEach
    void setUp() {
        service = new LoadService(LoadProperties.defaults());
    }

    @AfterEach
    void tearDown() {
        service.shutdown();
    }

    private static long processCpuNanos() {
        return ((OperatingSystemMXBean) ManagementFactory.getOperatingSystemMXBean()).getProcessCpuTime();
    }

    @Test
    void cpuBurnConsumesCpuForTheRequestedDurationAndThenStops() {
        long before = processCpuNanos();
        LoadStatus s = service.burnCpu(1, 1);
        assertThat(s.cpuBurnActive()).isTrue();
        await().atMost(Duration.ofSeconds(5)).until(() -> !service.status().cpuBurnActive());
        long used = processCpuNanos() - before;
        assertThat(used).isGreaterThan(600_000_000L); // ~1 core-second, with slack
    }

    /** Threads currently executing the burn loop (deterministic: independent of CPU contention). */
    private static long threadsInBurnLoop() {
        return Thread.getAllStackTraces().values().stream()
                .filter(frames -> java.util.Arrays.stream(frames)
                        .anyMatch(f -> "spinUntil".equals(f.getMethodName())))
                .count();
    }

    @Test
    void cpuBurnWithTwoCoresRunsTwoSpinningThreads() {
        service.burnCpu(2, 2);
        // Counting threads instead of CPU time keeps the test stable on a loaded machine.
        await().atMost(Duration.ofSeconds(5)).until(() -> threadsInBurnLoop() == 2);
        await().atMost(Duration.ofSeconds(5)).until(() -> !service.status().cpuBurnActive());
    }

    @Test
    void secondCpuBurnWhileActiveIsRejected() {
        service.burnCpu(1, 3);
        assertThatThrownBy(() -> service.burnCpu(1, 1)).isInstanceOf(IllegalStateException.class);
    }

    @Test
    void shutdownStopsTheBurn() {
        service.burnCpu(1, 30);
        service.shutdown();
        await().atMost(Duration.ofSeconds(5)).until(() -> !service.status().cpuBurnActive());
    }
}
