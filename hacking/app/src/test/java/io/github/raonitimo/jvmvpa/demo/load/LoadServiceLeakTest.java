// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import java.time.Duration;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class LoadServiceLeakTest {

    private static final long MB = LoadService.MB;
    private LoadService service;

    @BeforeEach
    void setUp() {
        service = new LoadService(new LoadProperties(0, 0, 0, 0, 0, 0, 0, 20));
    }

    @AfterEach
    void tearDown() {
        service.shutdown();
    }

    @Test
    void leakReportsActiveAndGrowsOverTime() throws InterruptedException {
        LoadStatus started = service.startLeak(600); // 10 MiB/s
        assertThat(started.leakActive()).isTrue();
        await().atMost(Duration.ofSeconds(5)).until(() -> service.status().leakedBytes() >= 2 * MB);
        long first = service.status().leakedBytes();
        Thread.sleep(300);
        assertThat(service.status().leakedBytes()).isGreaterThan(first);
    }

    @Test
    void leakRateIsApproximatelyTheRequestedOne() throws InterruptedException {
        service.startLeak(600); // 10 MiB/s
        Thread.sleep(1000);
        long leaked = service.status().leakedBytes();
        assertThat(leaked).isBetween(4 * MB, 16 * MB);
    }

    @Test
    void stopLeakStopsTheGrowthButKeepsWhatLeaked() throws InterruptedException {
        service.startLeak(600);
        await().atMost(Duration.ofSeconds(5)).until(() -> service.status().leakedBytes() >= MB);
        LoadStatus stopped = service.stopLeak();
        assertThat(stopped.leakActive()).isFalse();
        Thread.sleep(100); // let an in-flight tick finish
        long atStop = service.status().leakedBytes();
        Thread.sleep(300);
        assertThat(service.status().leakedBytes()).isEqualTo(atStop);
        assertThat(atStop).isPositive();
    }

    @Test
    void startingALeakAgainReplacesTheRateInsteadOfStackingTasks() throws InterruptedException {
        service.startLeak(600);
        service.startLeak(600);
        Thread.sleep(1000);
        assertThat(service.status().leakedBytes()).isLessThan(16 * MB);
    }

    @Test
    void releaseAlsoDropsLeakedMemory() throws InterruptedException {
        service.startLeak(600);
        await().atMost(Duration.ofSeconds(5)).until(() -> service.status().leakedBytes() >= MB);
        service.stopLeak();
        Thread.sleep(100);
        LoadStatus s = service.release();
        assertThat(s.leakedBytes()).isZero();
    }

    @Test
    void leakIsSeparateFromRetained() throws InterruptedException {
        service.retain(1, 1);
        service.startLeak(600);
        await().atMost(Duration.ofSeconds(5)).until(() -> service.status().leakedBytes() >= MB);
        assertThat(service.status().retainedBytes()).isEqualTo(MB);
    }
}
