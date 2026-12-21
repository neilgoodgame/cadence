import java.io.*;
import java.lang.management.*;
import javax.management.remote.*;
import static java.lang.management.ManagementFactory.*;

class Monitor {
    private static void nativeSummary(javax.management.MBeanServerConnection server) throws Exception {
        String summary = (String) server.invoke(
            new javax.management.ObjectName("com.sun.management:type=DiagnosticCommand"),
            "vmNativeMemory", new Object[]{new String[]{"summary", "scale=MB"}},
            new String[]{"[Ljava.lang.String;"});
        for (String line : summary.split("\n")) {
            if (line.contains("committed=")) System.err.println(line.trim());
        }
    }

    public static void main(String[] args) throws Exception {
        var url = new JMXServiceURL("service:jmx:rmi:///jndi/rmi://127.0.0.1:19018/jmxrmi");
        try (var client = JMXConnectorFactory.connect(url)) {
            var server = client.getMBeanServerConnection();
            var memory = getPlatformMXBean(server, MemoryMXBean.class);
            var threads = getPlatformMXBean(server, ThreadMXBean.class);
            var collectors = getPlatformMXBeans(server, GarbageCollectorMXBean.class);
            var os = getPlatformMXBean(server, com.sun.management.OperatingSystemMXBean.class);
            var direct = getPlatformMXBeans(server, BufferPoolMXBean.class).stream()
                .filter(pool -> pool.getName().equals("direct")).findFirst().orElseThrow();
            var input = new BufferedReader(new InputStreamReader(System.in));
            String command;
            while ((command = input.readLine()) != null) {
                if (command.equals("profile")) nativeSummary(server);
                long gc = 0;
                for (var collector : collectors) gc += collector.getCollectionTime();
                if (args.length > 0 && (command.equals("profile") || !args[0].equals("soak"))) {
                    var heap = memory.getHeapMemoryUsage();
                    System.err.printf("time=%d used=%d committed=%d max=%d nonheap=%d gc=%d direct=%d cpus=%d threads=%d%n",
                        System.currentTimeMillis(), heap.getUsed(), heap.getCommitted(), heap.getMax(),
                        memory.getNonHeapMemoryUsage().getUsed(), gc, direct.getMemoryUsed(),
                        os.getAvailableProcessors(), threads.getThreadCount());
                }
                System.out.printf("{\"cpus\":%d,\"max_heap_bytes\":%d,\"heap_bytes\":%d,\"threads\":%d,\"gc_ms\":%d,\"cpu_ns\":%d}%n",
                    os.getAvailableProcessors(), memory.getHeapMemoryUsage().getMax(),
                    memory.getHeapMemoryUsage().getUsed(), threads.getThreadCount(), gc, os.getProcessCpuTime());
            }
        }
    }
}
