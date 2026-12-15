// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import static org.assertj.core.api.Assertions.assertThat;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class LoadServiceRetainTest {

    private static final long MB = 1024 * 1024;
    private LoadService service;

    @BeforeEach
    void setUp() {
        service = new LoadService(LoadProperties.defaults());
    }

    @AfterEach
    void tearDown() {
        service.shutdown();
    }

    @Test
    void freshServiceReportsNothingHeld() {
        LoadStatus s = service.status();
        assertThat(s.retainedBytes()).isZero();
        assertThat(s.retainedObjects()).isZero();
        assertThat(s.leakActive()).isFalse();
        assertThat(s.churnActive()).isFalse();
        assertThat(s.cpuBurnActive()).isFalse();
        assertThat(s.nativeBytes()).isZero();
        assertThat(s.heapMaxBytes()).isPositive();
        assertThat(s.heapUsedBytes()).isPositive();
    }

    @Test
    void retainAddsTheRequestedBytesApproximately() {
        LoadStatus s = service.retain(8, 1);
        assertThat(s.retainedBytes()).isBetween(8 * MB, 9 * MB);
        assertThat(service.status().retainedBytes()).isEqualTo(s.retainedBytes());
    }

    @Test
    void retainUsesSmallObjectsOfTheRequestedSize() {
        LoadStatus s = service.retain(4, 2);
        assertThat(s.retainedObjects()).isEqualTo(4 * MB / (2 * 1024));
    }

    @Test
    void retainAccumulatesAcrossCalls() {
        service.retain(2, 1);
        LoadStatus s = service.retain(3, 1);
        assertThat(s.retainedBytes()).isBetween(5 * MB, 6 * MB);
    }

    @Test
    void releaseDropsAllReferences() {
        service.retain(4, 1);
        LoadStatus s = service.release();
        assertThat(s.retainedBytes()).isZero();
        assertThat(s.retainedObjects()).isZero();
        assertThat(service.status().retainedBytes()).isZero();
    }

    @Test
    void releaseActuallyMakesTheMemoryCollectable() {
        service.retain(32, 1);
        service.release();
        System.gc();
        // After a full GC the 32 MiB must be gone from the heap again.
        long before = usedHeap();
        service.retain(32, 1);
        service.release();
        System.gc();
        assertThat(usedHeap()).isLessThan(before + 8 * MB);
    }

    private static long usedHeap() {
        Runtime rt = Runtime.getRuntime();
        return rt.totalMemory() - rt.freeMemory();
    }
}
