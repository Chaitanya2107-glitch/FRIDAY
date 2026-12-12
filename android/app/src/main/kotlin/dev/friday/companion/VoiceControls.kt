package dev.friday.companion

import android.Manifest
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaDataSource
import android.media.MediaPlayer
import android.media.MediaRecorder
import android.os.SystemClock
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material3.Button
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import dev.friday.core.RequestRefused
import kotlinx.coroutines.*
import kotlinx.serialization.json.*
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.Base64
import java.util.concurrent.atomic.AtomicBoolean

private const val SAMPLE_RATE = 16_000
private const val MAX_SECONDS = 15
private const val MAX_FRAMES = SAMPLE_RATE * MAX_SECONDS
private const val READ_FRAMES = SAMPLE_RATE / 50

private enum class VoiceStage { Idle, Opening, Recording, Sending, Playing }

private fun Settings.canSendVoice() = paired && !forgetting() && System.currentTimeMillis() >= pausedUntil()

@Composable internal fun VoiceControls(activity: MainActivity) {
    val repo = activity.repository
    val settings = repo.settings
    val scope = rememberCoroutineScope()
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    val finish = remember { AtomicBoolean() }
    var task by remember { mutableStateOf<Job?>(null) }
    var stage by remember { mutableStateOf(VoiceStage.Idle) }
    var speak by remember { mutableStateOf(settings.spokenVoiceReplies) }
    var status by remember { mutableStateOf("") }
    var reply by remember { mutableStateOf("") }
    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        status = if (granted) "Tap Push to talk to begin." else "Allow microphone access in Android settings to record a clip."
    }

    DisposableEffect(lifecycle) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_PAUSE) task?.cancel()
        }
        lifecycle.addObserver(observer)
        onDispose { lifecycle.removeObserver(observer); task?.cancel() }
    }

    HorizontalDivider()
    Text("Voice", style = MaterialTheme.typography.titleLarge)
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
        Text("Spoken replies on this phone", Modifier.weight(1f))
        Switch(checked = speak, onCheckedChange = { on ->
            settings.spokenVoiceReplies = on
            speak = on
            if (!on && stage == VoiceStage.Playing) task?.cancel()
        }, modifier = Modifier.semantics { contentDescription = "Spoken replies on this phone" })
    }
    when (stage) {
        VoiceStage.Idle -> Button(onClick = {
            if (!lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)) return@Button
            if (!settings.canSendVoice()) { status = "Resume the companion connection to send voice clips."; return@Button }
            if (!activity.granted(Manifest.permission.RECORD_AUDIO)) {
                permission.launch(Manifest.permission.RECORD_AUDIO)
                return@Button
            }
            finish.set(false)
            status = ""
            reply = ""
            stage = VoiceStage.Opening
            task = scope.launch {
                try {
                    val clip = captureVoice(activity, finish) { stage = VoiceStage.Recording }
                    if (clip == null) { status = "No audio captured. Try again."; return@launch }
                    stage = VoiceStage.Sending
                    val requestedSpeech = settings.spokenVoiceReplies
                    val response = runInterruptible(Dispatchers.IO) {
                        check(settings.canSendVoice())
                        repo.client().json("POST", "voice", buildJsonObject {
                            put("audio", clip)
                            put("speak", requestedSpeech)
                        }).body
                    }
                    val result = response["result"]?.jsonPrimitive?.contentOrNull
                    val data = response["data"] as? JsonObject
                    reply = data?.get("text")?.jsonPrimitive?.contentOrNull ?: when (result) {
                        "approval_required" -> "Check FRIDAY on your laptop, or review the phone approval notification."
                        else -> "The laptop did not return a voice reply."
                    }
                    val audio = (data?.get("audio") as? JsonPrimitive)?.contentOrNull
                    if (audio != null && result == "completed" && requestedSpeech && settings.spokenVoiceReplies) {
                        stage = VoiceStage.Playing
                        playVoiceReply(audio)
                    }
                } catch (cancelled: CancellationException) {
                    throw cancelled
                } catch (_: RequestRefused) {
                    status = "The laptop declined the voice clip. Check your pairing and voice settings."
                } catch (_: Exception) {
                    status = when (stage) {
                        VoiceStage.Opening, VoiceStage.Recording -> "Could not record. Check microphone access and whether the phone is paused."
                        VoiceStage.Playing -> "The spoken reply could not play."
                        else -> "No reply from the laptop. Check FRIDAY before repeating the command."
                    }
                } finally {
                    stage = VoiceStage.Idle
                    task = null
                }
            }
        }) { Text("Push to talk") }
        VoiceStage.Opening -> Text("Opening microphone…", Modifier.semantics { liveRegion = LiveRegionMode.Polite })
        VoiceStage.Recording -> {
            Text("Recording. Sends after 15 seconds.", Modifier.semantics { liveRegion = LiveRegionMode.Polite })
            Row {
                Button(onClick = { finish.set(true) }) { Text("Send voice clip") }
                OutlinedButton(onClick = { status = "Clip discarded."; task?.cancel() }) { Text("Cancel") }
            }
        }
        VoiceStage.Sending -> Text("Waiting for your laptop…", Modifier.semantics { liveRegion = LiveRegionMode.Polite })
        VoiceStage.Playing -> OutlinedButton(onClick = { task?.cancel() }) { Text("Stop spoken reply") }
    }
    if (status.isNotBlank()) Text(status, Modifier.semantics { liveRegion = LiveRegionMode.Polite })
    if (reply.isNotBlank()) Text(reply, Modifier.semantics { liveRegion = LiveRegionMode.Polite })
}

private suspend fun captureVoice(activity: MainActivity, finish: AtomicBoolean, recording: () -> Unit): String? = withContext(Dispatchers.IO) {
    val settings = activity.repository.settings
    val audio = checkNotNull(activity.getSystemService(AudioManager::class.java))
    check(settings.canSendVoice() && !audio.isMicrophoneMute)
    val minBuffer = AudioRecord.getMinBufferSize(SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
    check(minBuffer > 0)
    if (activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) throw SecurityException()
    val record = AudioRecord.Builder().setAudioSource(MediaRecorder.AudioSource.VOICE_RECOGNITION)
        .setAudioFormat(AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
            .setSampleRate(SAMPLE_RATE).setChannelMask(AudioFormat.CHANNEL_IN_MONO).build())
        .setBufferSizeInBytes(maxOf(minBuffer, READ_FRAMES * 4)).build()
    val pcm = ShortArray(MAX_FRAMES)
    try {
        ensureActive()
        check(settings.canSendVoice() && !audio.isMicrophoneMute)
        record.startRecording()
        check(record.recordingState == AudioRecord.RECORDSTATE_RECORDING)
        var frames = 0
        val deadline = SystemClock.elapsedRealtime() + MAX_SECONDS * 1000L
        withContext(Dispatchers.Main.immediate) { recording() }
        while (!finish.get() && frames < MAX_FRAMES && SystemClock.elapsedRealtime() < deadline) {
            ensureActive()
            check(settings.canSendVoice() && !audio.isMicrophoneMute && record.activeRecordingConfiguration?.isClientSilenced != true)
            val read = record.read(pcm, frames, minOf(READ_FRAMES, MAX_FRAMES - frames), AudioRecord.READ_NON_BLOCKING)
            check(read >= 0)
            frames += read
            if (read == 0) delay(10)
        }
        record.stop()
        ensureActive()
        if (frames == 0 || pcm.all { it == 0.toShort() }) return@withContext null
        val wav = voiceWav(pcm, frames)
        try { Base64.getEncoder().encodeToString(wav) } finally { wav.fill(0) }
    } finally {
        record.release()
        pcm.fill(0)
    }
}

internal fun voiceWav(pcm: ShortArray, frames: Int): ByteArray {
    require(frames in 1..minOf(pcm.size, MAX_FRAMES))
    val dataBytes = frames * Short.SIZE_BYTES
    return ByteBuffer.allocate(44 + dataBytes).order(ByteOrder.LITTLE_ENDIAN).run {
        put("RIFF".toByteArray()); putInt(36 + dataBytes); put("WAVEfmt ".toByteArray()); putInt(16)
        putShort(1); putShort(1); putInt(SAMPLE_RATE); putInt(SAMPLE_RATE * Short.SIZE_BYTES)
        putShort(2); putShort(16); put("data".toByteArray()); putInt(dataBytes)
        asShortBuffer().put(pcm, 0, frames)
        array()
    }
}

private suspend fun playVoiceReply(encoded: String) = withContext(Dispatchers.IO) {
    val wav = Base64.getDecoder().decode(encoded)
    val player = MediaPlayer()
    try {
        require(wav.size >= 44 && String(wav, 0, 4, Charsets.US_ASCII) == "RIFF" &&
            String(wav, 8, 4, Charsets.US_ASCII) == "WAVE")
        player.setAudioAttributes(AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
        player.setDataSource(object : MediaDataSource() {
            override fun getSize() = wav.size.toLong()
            override fun close() = Unit
            override fun readAt(position: Long, buffer: ByteArray, offset: Int, size: Int): Int {
                if (position !in 0 until wav.size.toLong()) return -1
                val start = position.toInt()
                val count = minOf(size, wav.size - start)
                wav.copyInto(buffer, offset, start, start + count)
                return count
            }
        })
        player.prepare()
        ensureActive()
        player.start()
        while (player.isPlaying) delay(40)
    } finally {
        player.release()
        wav.fill(0)
    }
}
