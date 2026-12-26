package app.oziel.remote

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * Outbound encrypted relay client matching site/remote/index.html & oziel/daemon.py.
 */
class RelayClient(
    private val relayUrl: String = DEFAULT_RELAY_URL,
    private val hostId: String,
    sessionKey: ByteArray? = null,
    private val onStatus: (String) -> Unit,
    private val onJson: (JSONObject) -> Unit,
    private val onScreenshot: (ByteArray) -> Unit,
    private val onPcmDown: (ByteArray) -> Unit,
) {
    private val cipher: E2EECipher? = sessionKey?.let { E2EECipher(it, role = "client") }
    private val client = OkHttpClient.Builder()
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    private var ws: WebSocket? = null

    fun connect() {
        val url = "${relayUrl.trimEnd('/')}/v1/ws/$hostId?role=client"
        val req = Request.Builder()
            .url(url)
            .header("User-Agent", "Oziel-Android/0.1")
            .build()
        onStatus("Connecting…")
        ws = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                onStatus("Relay Ready")
                sendCommand(JSONObject().put("type", "hello").put("last_seq", 0))
                sendCommand(JSONObject().put("type", "session.list"))
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                runCatching {
                    val obj = JSONObject(text)
                    val active = cipher
                    if (active != null && obj.has("ct") && obj.has("ctr")) {
                        val pt = active.decrypt(obj)
                        onJson(JSONObject(String(pt, Charsets.UTF_8)))
                    } else {
                        onJson(obj)
                    }
                }
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                val arr = bytes.toByteArray()
                if (arr.isEmpty()) return
                when (arr[0]) {
                    FRAME_PCM_DOWN -> onPcmDown(arr.copyOfRange(1, arr.size))
                    FRAME_SCREENSHOT -> onScreenshot(arr.copyOfRange(1, arr.size))
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                onStatus("Offline")
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                onStatus("Disconnected")
            }
        })
    }

    fun sendCommand(obj: JSONObject): Boolean {
        val active = cipher
        val payload = if (active != null) {
            active.encrypt(obj.toString().toByteArray(Charsets.UTF_8)).toString()
        } else {
            obj.toString()
        }
        return ws?.send(payload) ?: false
    }

    fun sendPcmUp(pcm16k: ByteArray): Boolean {
        val frame = ByteArray(1 + pcm16k.size)
        frame[0] = FRAME_PCM_UP
        System.arraycopy(pcm16k, 0, frame, 1, pcm16k.size)
        return ws?.send(frame.toByteString()) ?: false
    }

    fun close() {
        ws?.close(1000, "closed")
        ws = null
    }

    companion object {
        const val DEFAULT_RELAY_URL = "wss://oziel-relay.oziel-relay.workers.dev"
        const val FRAME_PCM_UP: Byte = 0x01
        const val FRAME_PCM_DOWN: Byte = 0x02
        const val FRAME_SCREENSHOT: Byte = 0x03
    }
}
