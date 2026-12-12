package dev.friday.companion

import java.nio.ByteBuffer
import java.nio.ByteOrder
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class VoiceClipTest {
    @Test fun wavUsesMonoPcm16At16KhzAndCapsClipAtFifteenSeconds() {
        val samples = ShortArray(240_001).apply { this[0] = -12345; this[239_999] = 12345 }
        val bytes = voiceWav(samples, 240_000)
        val wav = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
        assertEquals(480_044, bytes.size)
        assertEquals("RIFF", String(bytes, 0, 4, Charsets.US_ASCII))
        assertEquals(480_036, wav.getInt(4))
        assertEquals("WAVEfmt ", String(bytes, 8, 8, Charsets.US_ASCII))
        assertEquals(1, wav.getShort(20).toInt())
        assertEquals(1, wav.getShort(22).toInt())
        assertEquals(16_000, wav.getInt(24))
        assertEquals(16, wav.getShort(34).toInt())
        assertEquals("data", String(bytes, 36, 4, Charsets.US_ASCII))
        assertEquals(480_000, wav.getInt(40))
        assertEquals(-12345, wav.getShort(44).toInt())
        assertEquals(12345, wav.getShort(bytes.size - 2).toInt())
        assertThrows(IllegalArgumentException::class.java) { voiceWav(samples, samples.size) }
        assertThrows(IllegalArgumentException::class.java) { voiceWav(samples, 0) }
    }
}
