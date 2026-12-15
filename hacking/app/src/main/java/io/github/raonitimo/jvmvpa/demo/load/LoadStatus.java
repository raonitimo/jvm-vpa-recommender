// SPDX-License-Identifier: AGPL-3.0-or-later
package io.github.raonitimo.jvmvpa.demo.load;

/** Snapshot of everything the load service currently holds or does. */
public record LoadStatus(
        long retainedBytes,
        long retainedObjects,
        long leakedBytes,
        boolean leakActive,
        long churnedBytesTotal,
        boolean churnActive,
        long nativeBytes,
        boolean cpuBurnActive,
        long heapUsedBytes,
        long heapMaxBytes) {}
