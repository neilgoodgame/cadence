import java.nio.file.Path;
import java.util.Locale;
import jdk.jfr.consumer.RecordingFile;

/** Inclusive sampled allocation weights. Nested frames overlap. */
class AllocationSites {
    public static void main(String[] args) throws Exception {
        long start = Long.parseLong(args[1]);
        long end = Long.parseLong(args[2]);
        long samples = 0, total = 0, streams = 0, projections = 0;
        try (var file = new RecordingFile(Path.of(args[0]))) {
            while (file.hasMoreEvents()) {
                var event = file.readEvent();
                if (!event.getEventType().getName().equals("jdk.ObjectAllocationSample")) continue;
                long time = event.getStartTime().toEpochMilli();
                if (time < start || time > end) continue;
                long weight = event.getLong("weight");
                total += weight;
                samples++;
                if (event.getStackTrace() == null) continue;
                boolean stream = false, projection = false;
                for (var frame : event.getStackTrace().getFrames()) {
                    var method = frame.getMethod();
                    String name = method.getType().getName() + "." + method.getName();
                    stream |= name.equals("com.cadence.api.activities.StreamService.getStreams");
                    projection |= name.equals("org.springframework.data.projection.ProxyProjectionFactory.createProjection");
                }
                if (stream) streams += weight;
                if (projection) projections += weight;
            }
        }
        if (total == 0) throw new IllegalArgumentException("No allocation samples in time window");
        System.out.printf(Locale.ROOT, "Samples %d, StreamService %.1f%%, projection factory %.1f%%%n",
            samples, 100.0 * streams / total, 100.0 * projections / total);
    }
}
