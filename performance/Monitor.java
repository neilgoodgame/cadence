import java.io.*;
import java.lang.management.*;
import javax.management.remote.*;
import static java.lang.management.ManagementFactory.*;

class Monitor {
    public static void main(String[] args) throws Exception {
        var url = new JMXServiceURL("service:jmx:rmi:///jndi/rmi://127.0.0.1:19018/jmxrmi");
        try (var client = JMXConnectorFactory.connect(url)) {
            var server = client.getMBeanServerConnection();
            var memory = getPlatformMXBean(server, MemoryMXBean.class);
            var threads = getPlatformMXBean(server, ThreadMXBean.class);
            var collectors = getPlatformMXBeans(server, GarbageCollectorMXBean.class);
            var os = getPlatformMXBean(server, com.sun.management.OperatingSystemMXBean.class);
            var input = new BufferedReader(new InputStreamReader(System.in));
            while (input.readLine() != null) {
                long gc = 0;
                for (var collector : collectors) gc += collector.getCollectionTime();
                System.out.printf("{\"heap_bytes\":%d,\"threads\":%d,\"gc_ms\":%d,\"cpu_ns\":%d}%n",
                    memory.getHeapMemoryUsage().getUsed(), threads.getThreadCount(), gc, os.getProcessCpuTime());
            }
        }
    }
}
