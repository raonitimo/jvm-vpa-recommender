// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

import static org.assertj.core.api.Assertions.assertThat;

import java.lang.management.BufferPoolMXBean;
import java.lang.management.ManagementFactory;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class LoadServiceNativeTest {

    private static final long MB = LoadService.MB;
    private LoadService service;

    @BeforeEach
    void setUp() {
        service = new LoadService(LoadProperties.defaults());
    }

    @AfterEach
    void tearDown() {
        service.shutdown();
    }

    private static long directBytesInUse() {
        return ManagementFactory.getPlatformMXBeans(BufferPoolMXBean.class).stream()
                .filter(p -> p.getName().equals("direct"))
                .mapToLong(BufferPoolMXBean::getMemoryUsed)
                .sum();
    }

    @Test
    void nativeAllocatesOffHeapMemory() {
        long before = directBytesInUse();
        LoadStatus s = service.allocateNative(16);
        assertThat(s.nativeBytes()).isEqualTo(16 * MB);
        assertThat(directBytesInUse() - before).isGreaterThanOrEqualTo(16 * MB);
    }

    @Test
    void nativeAccumulates() {
        service.allocateNative(4);
        assertThat(service.allocateNative(4).nativeBytes()).isEqualTo(8 * MB);
    }

    @Test
    void nativeDoesNotTouchTheHeapRetainedCounters() {
        LoadStatus s = service.allocateNative(4);
        assertThat(s.retainedBytes()).isZero();
    }

    @Test
    void releaseFreesTheNativeBuffersImmediatelyWithoutWaitingForGc() {
        long before = directBytesInUse();
        service.allocateNative(16);
        LoadStatus s = service.release();
        assertThat(s.nativeBytes()).isZero();
        // No System.gc() here: the buffers must be freed eagerly, not by a Cleaner after a GC.
        assertThat(directBytesInUse()).isLessThanOrEqualTo(before + 1 * MB);
    }
}
