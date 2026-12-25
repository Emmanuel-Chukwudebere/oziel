package app.oziel.remote

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import org.json.JSONObject

private val Obsidian = Color(0xFF101010)
private val SurfaceDark = Color(0xFF1A1A18)
private val Amber = Color(0xFFC4872C)
private val Cream = Color(0xFFF7F2E8)

class MainActivity : ComponentActivity() {
    private var relay: RelayClient? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            MaterialTheme(
                colorScheme = darkColorScheme(
                    background = Obsidian,
                    surface = SurfaceDark,
                    primary = Amber,
                    onBackground = Cream,
                    onSurface = Cream,
                )
            ) {
                var hostId by remember { mutableStateOf("") }
                var status by remember { mutableStateOf("Unpaired") }
                var streaming by remember { mutableStateOf(false) }

                Column(
                    modifier = Modifier
                        .fillMaxSize()
                        .background(Obsidian)
                        .padding(20.dp),
                    verticalArrangement = Arrangement.spacedBy(14.dp),
                ) {
                    Text("Oziel Remote", style = MaterialTheme.typography.headlineMedium, color = Cream)
                    Text("Status: $status", color = Amber)

                    OutlinedTextField(
                        value = hostId,
                        onValueChange = { hostId = it.trim() },
                        label = { Text("Laptop ID from pairing") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )

                    Button(
                        onClick = {
                            if (hostId.isEmpty()) return@Button
                            relay?.close()
                            relay = RelayClient(
                                hostId = hostId,
                                onStatus = { s -> runOnUiThread { status = s } },
                                onJson = { obj ->
                                    runOnUiThread {
                                        if (obj.optString("type") == "notice") {
                                            status = obj.optString("text", status)
                                        }
                                    }
                                },
                                onScreenshot = { runOnUiThread { status = "Snapshot received" } },
                                onPcmDown = { },
                            ).also { it.connect() }
                            startForegroundService(Intent(this@MainActivity, OzielForegroundService::class.java))
                        },
                        colors = ButtonDefaults.buttonColors(containerColor = Amber, contentColor = Obsidian),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text("Connect Privately")
                    }

                    Row(horizontalArrangement = Arrangement.spacedBy(10.dp), modifier = Modifier.fillMaxWidth()) {
                        Button(
                            onClick = { relay?.sendCommand(JSONObject().put("type", "eyes.capture")) },
                            modifier = Modifier.weight(1f),
                        ) { Text("Peek Screen") }

                        Button(
                            onClick = {
                                streaming = !streaming
                                val cmd = if (streaming) {
                                    JSONObject().put("type", "stream.start").put("fps", 2).put("mode", "fast")
                                } else {
                                    JSONObject().put("type", "stream.stop")
                                }
                                relay?.sendCommand(cmd)
                            },
                            modifier = Modifier.weight(1f),
                        ) { Text(if (streaming) "Stop Live" else "Live View") }
                    }

                    Row(horizontalArrangement = Arrangement.spacedBy(10.dp), modifier = Modifier.fillMaxWidth()) {
                        Button(
                            onClick = { relay?.sendCommand(JSONObject().put("type", "trash.undo")) },
                            modifier = Modifier.weight(1f),
                        ) { Text("Undo Delete") }

                        Button(
                            onClick = { relay?.sendCommand(JSONObject().put("type", "system.lock")) },
                            modifier = Modifier.weight(1f),
                        ) { Text("Lock PC") }
                    }
                }
            }
        }
    }

    override fun onDestroy() {
        relay?.close()
        super.onDestroy()
    }
}
