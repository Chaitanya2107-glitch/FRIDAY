package dev.friday.companion

import android.app.KeyguardManager
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material3.Button
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.core.app.NotificationCompat
import androidx.core.app.RemoteInput
import kotlinx.coroutines.*
import kotlinx.serialization.json.*

internal object OcrReply {
    const val TEXT = "ocr_corrected_text"

    fun title(data: JsonObject) = when (data["verification"]?.jsonPrimitive?.content) {
        "verified" -> "FRIDAY · Verified solution"
        "failed" -> "FRIDAY · Verification failed"
        "unverified" -> "FRIDAY · Unverified result"
        else -> "FRIDAY · Photo scan"
    }

    fun valid(text: String) = text.isNotBlank() && text.length <= 1600 &&
        text.none { it < ' ' && it !in "\n\r\t" }

    fun confirm(repo: Repository, row: InboxRow, text: String) {
        check(row.type == "ocr_review" && row.expiresAt > System.currentTimeMillis() / 1000.0)
        check(!repo.settings.forgetting() && repo.settings.pausedUntil() <= System.currentTimeMillis())
        require(valid(text))
        val data = Json.parseToJsonElement(row.payload).jsonObject
        repo.client().json("POST", "phone/ocr/confirm", buildJsonObject {
            put("id", row.id); put("token", data.getValue("token")); put("confirmed", true); put("text", text)
        })
    }

    fun notify(context: Context, row: InboxRow, status: String = "") {
        if (Build.VERSION.SDK_INT >= 33 && !context.granted(android.Manifest.permission.POST_NOTIFICATIONS)) return
        val manager = context.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(NotificationChannel("ocr", "Laptop photo reviews", NotificationManager.IMPORTANCE_DEFAULT))
        val uri = Uri.parse("friday-ocr://review/${row.id}")
        val open = PendingIntent.getActivity(context, 0, Intent(context, HandoffActivity::class.java).setData(uri).putExtra("inbox", row.id),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val data = Json.parseToJsonElement(row.payload).jsonObject
        val review = row.type == "ocr_review"
        val raw = data["text"]?.jsonPrimitive?.content.orEmpty()
        val low = data["needs_typing"]?.jsonPrimitive?.booleanOrNull == true
        val body = if (review) "I read:\n$raw\n" + (if (low) "Reading uncertain. Retake the photo or type the problem." else "Review or correct the text to confirm.") else raw
        val notification = NotificationCompat.Builder(context, "ocr").setSmallIcon(R.drawable.ic_friday)
            .setContentTitle(if (review) "FRIDAY · Review problem" else title(data))
            .setContentText(status.ifEmpty { body.take(120) })
            .setStyle(NotificationCompat.BigTextStyle().bigText(listOf(status, body).filter { it.isNotBlank() }.joinToString("\n")))
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE).setContentIntent(open).setAutoCancel(true)
            .setAllowSystemGeneratedContextualActions(false)
            .setTimeoutAfter(((row.expiresAt * 1000).toLong() - System.currentTimeMillis()).coerceAtLeast(1))
        if (review) {
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
            val reply = PendingIntent.getBroadcast(context, 0, Intent(context, OcrReplyReceiver::class.java).setData(uri), flags)
            val input = RemoteInput.Builder(TEXT).setLabel("Type the problem").build()
            notification.addAction(0, "Review", open)
                .addAction(NotificationCompat.Action.Builder(0, "Type and solve", reply).addRemoteInput(input)
                    .setAuthenticationRequired(true).setAllowGeneratedReplies(false).build())
        }
        manager.notify(row.id.hashCode(), notification.build())
    }
}

class OcrReplyReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (context.getSystemService(KeyguardManager::class.java).isDeviceLocked) return
        val id = intent.data?.lastPathSegment?.takeIf { it.matches(Regex("[A-Za-z0-9_-]{16,80}")) } ?: return
        val text = RemoteInput.getResultsFromIntent(intent)?.getCharSequence(OcrReply.TEXT)?.toString() ?: return
        val callback = goAsync()
        CoroutineScope(Dispatchers.IO).launch {
            try {
                val repo = context.repository
                val row = repo.database.handoff().inbox(id) ?: return@launch
                runCatching { OcrReply.confirm(repo, row, text) }.onSuccess {
                    context.getSystemService(NotificationManager::class.java).cancel(id.hashCode())
                }.onFailure {
                    OcrReply.notify(context, row, "Could not confirm. Open the review or retake the photo.")
                }
            } finally { callback.finish() }
        }
    }
}

@Composable
internal fun OcrReview(row: InboxRow, repo: Repository) {
    val data = remember(row.payload) { Json.parseToJsonElement(row.payload).jsonObject }
    val low = data["needs_typing"]?.jsonPrimitive?.booleanOrNull == true
    val reading = data["text"]?.jsonPrimitive?.content.orEmpty()
    var text by remember(row.id) { mutableStateOf(if (low) "" else reading) }
    var busy by remember(row.id) { mutableStateOf(false) }
    var status by remember(row.id) { mutableStateOf("") }
    var sent by remember(row.id) { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    if (low) Text("I read:\n$reading\nReading uncertain. Retake the photo or type the problem.")
    OutlinedTextField(text, { text = it }, label = { Text(if (low) "Type the problem" else "I read:") },
        modifier = Modifier.fillMaxWidth(), minLines = 3, enabled = !sent && !busy)
    Text("Handwriting is unreliable. Use clear printed text.")
    Button(enabled = OcrReply.valid(text) && !busy && !sent, onClick = {
        val choice = text
        busy = true
        scope.launch {
            try {
                withContext(Dispatchers.IO) { OcrReply.confirm(repo, row, choice) }
                sent = true; status = "Confirmed. The answer will arrive in the inbox."
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { status = "Could not confirm. Reconnect or retake the photo if the review expired." }
            finally { busy = false }
        }
    }) { Text("Confirm and solve") }
    if (status.isNotEmpty()) Text(status)
}
