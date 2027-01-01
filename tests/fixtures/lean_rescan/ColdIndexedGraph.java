import org.neo4j.dbms.api.*;
import org.neo4j.configuration.*;
import org.neo4j.configuration.connectors.*;
import org.neo4j.configuration.helpers.SocketAddress;
import java.nio.file.*;
import java.util.Map;
public class ColdIndexedGraph {
 public static void main(String[] args) throws Exception {
 var db = new DatabaseManagementServiceBuilder(Path.of(args[0]).toAbsolutePath())
 .setConfig(BoltConnector.enabled,true).setConfig(BoltConnector.listen_address,new SocketAddress("127.0.0.1",27683))
 .setConfig(HttpConnector.enabled,false).setConfig(HttpsConnector.enabled,false)
 .setConfig(GraphDatabaseSettings.auth_enabled,true)
 .setConfig(GraphDatabaseSettings.keep_logical_logs,"1 files")
 .setConfig(GraphDatabaseSettings.check_point_interval_time,java.time.Duration.ofMinutes(3))
 .setConfig(GraphDatabaseSettings.pagecache_memory,1073741824L).build();
 try {
 var input = new java.io.BufferedReader(new java.io.InputStreamReader(System.in));
 db.database("system").executeTransactionally("ALTER USER neo4j SET PASSWORD $pw CHANGE NOT REQUIRED", Map.of("pw",input.readLine()));
 System.out.println("READY");
 input.readLine();
 } finally { db.shutdown(); }
 }
}
