package app.oziel.remote

import android.util.Base64
import org.json.JSONObject
import java.nio.ByteBuffer
import java.nio.ByteOrder
import javax.crypto.Cipher
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * AES-256-GCM envelope matching oziel/pairing.py E2EECipher byte-for-byte.
 *
 * Nonce layout (12 bytes): 4-byte direction prefix ("C2H\0" or "H2C\0")
 * + 8-byte big-endian monotonic counter. Enforces strict anti-replay.
 */
class E2EECipher(key: ByteArray, role: String = "client") {
    private val keySpec: SecretKeySpec
    private val txPrefix: ByteArray
    private val rxPrefix: ByteArray
    private var txCtr: Long = 0L
    private var rxMax: Long = 0L
    private val lock = Any()

    init {
        require(key.size == 32) { "E2EE key must be 32 bytes" }
        require(role == "client" || role == "host") { "role must be 'client' or 'host'" }
        keySpec = SecretKeySpec(key.copyOf(), "AES")
        txPrefix = if (role == "client") byteArrayOf('C'.code.toByte(), '2'.code.toByte(), 'H'.code.toByte(), 0)
        else byteArrayOf('H'.code.toByte(), '2'.code.toByte(), 'C'.code.toByte(), 0)
        rxPrefix = if (role == "client") byteArrayOf('H'.code.toByte(), '2'.code.toByte(), 'C'.code.toByte(), 0)
        else byteArrayOf('C'.code.toByte(), '2'.code.toByte(), 'H'.code.toByte(), 0)
    }

    private fun buildNonce(prefix: ByteArray, ctr: Long): ByteArray =
        ByteBuffer.allocate(12)
            .order(ByteOrder.BIG_ENDIAN)
            .put(prefix)
            .putLong(ctr)
            .array()

    fun encrypt(plaintext: ByteArray, aad: ByteArray? = null): JSONObject {
        val ctr: Long
        synchronized(lock) {
            txCtr += 1L
            ctr = txCtr
        }
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, keySpec, GCMParameterSpec(128, buildNonce(txPrefix, ctr)))
        if (aad != null && aad.isNotEmpty()) {
            cipher.updateAAD(aad)
        }
        val ct = cipher.doFinal(plaintext)
        val encoded = Base64.encodeToString(ct, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
        return JSONObject().put("ctr", ctr).put("ct", encoded)
    }

    fun decrypt(envelope: JSONObject, aad: ByteArray? = null): ByteArray {
        val ctr = envelope.getLong("ctr")
        val ctB64 = envelope.getString("ct")
        synchronized(lock) {
            require(ctr > rxMax) { "replayed or out-of-order E2EE frame" }
        }
        val ct = Base64.decode(ctB64, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, keySpec, GCMParameterSpec(128, buildNonce(rxPrefix, ctr)))
        if (aad != null && aad.isNotEmpty()) {
            cipher.updateAAD(aad)
        }
        val plain = cipher.doFinal(ct)
        synchronized(lock) {
            if (ctr > rxMax) rxMax = ctr
        }
        return plain
    }

    companion object {
        fun decodeKeyBase64Url(b64u: String): ByteArray =
            Base64.decode(b64u, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
    }
}
