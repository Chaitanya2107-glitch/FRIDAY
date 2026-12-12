package dev.friday.companion

import android.app.AppOpsManager
import android.app.usage.UsageEvents
import android.app.usage.UsageStatsManager
import android.content.Context
import android.os.PowerManager
import android.os.Process
import kotlinx.serialization.json.*

fun Context.hasUsageAccess(): Boolean = getSystemService(AppOpsManager::class.java)
    .unsafeCheckOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS, Process.myUid(), packageName) == AppOpsManager.MODE_ALLOWED

class UsageCollector(private val context: Context, private val repo: Repository,
                     private val clock: () -> Long = System::currentTimeMillis) {
    private var since = 0L
    private var legacySince = 0L
    private var checked = clock()
    private var foreground: String? = null
    @Synchronized fun reset() { foreground = null; since = 0; legacySince = 0; checked = clock() }
    @Synchronized fun screenOff() {
        if (enabled()) flush(clock())
        reset()
    }
    private fun flush(end: Long, transition: Boolean = true) {
        val pkg = foreground ?: return
        val start = since
        if (end <= start) return
        val info = runCatching { context.packageManager.getApplicationInfo(pkg, 0) }.getOrNull()
        val category = info?.category?.takeIf { it in -1..8 } ?: -1
        repo.record("app_category") { buildJsonObject {
            put("category", category); put("start", start / 1000.0); put("end", end / 1000.0)
        } }
        val legacyStart = legacySince
        if (transition || end - legacyStart >= 300000) {
            legacySince = end
            repo.record("app_usage") { buildJsonObject {
                put("package", pkg.take(200)); put("label", safeLabel(info?.loadLabel(context.packageManager)?.toString() ?: pkg))
                put("category", category); put("start", legacyStart / 1000.0); put("end", end / 1000.0)
            } }
        }
        since = end
    }
    private fun enabled() = repo.collecting("app_category") || repo.collecting("app_usage")
    @Synchronized fun poll() {
        if (!enabled() || !context.hasUsageAccess()) { reset(); return }
        if (!context.getSystemService(PowerManager::class.java).isInteractive) { screenOff(); return }
        val now = clock()
        val events = context.getSystemService(UsageStatsManager::class.java).queryEvents(checked, now)
        val event = UsageEvents.Event()
        while (events.hasNextEvent()) {
            events.getNextEvent(event)
            if (event.eventType == UsageEvents.Event.ACTIVITY_RESUMED && event.packageName != foreground) {
                flush(event.timeStamp.coerceAtMost(now)); foreground = event.packageName
                since = event.timeStamp.coerceAtLeast(checked); legacySince = since
            } else if (event.eventType == UsageEvents.Event.ACTIVITY_PAUSED && event.packageName == foreground) {
                flush(event.timeStamp.coerceAtMost(now)); foreground = null
            }
        }
        checked = now
        if (foreground != null && (repo.collecting("app_category") || now - since >= 300000)) {
            flush(now, transition = false)
        }
    }
}
