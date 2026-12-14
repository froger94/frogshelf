package com.audiobookshelf.app.push

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.audiobookshelf.app.R
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.util.concurrent.TimeUnit

/** Approve/Deny buttons on admins' notifications: calls the broker with the notification's one-off key. */
class FrogshelfActionReceiver : BroadcastReceiver() {
  override fun onReceive(context: Context, intent: Intent) {
    val kind = intent.getStringExtra("kind") ?: return
    val id = intent.getStringExtra("id") ?: return
    val key = intent.getStringExtra("key") ?: return
    val decision = intent.getStringExtra("decision") ?: return
    val notificationId = FrogshelfMessagingService.notificationId(kind, id)
    val broker = FrogshelfPush.brokerUrl(context)
    val what = if (kind == "signup") "Account request" else "Book request"
    val channel = if (kind == "signup") "signups" else "requests"
    fun show(text: String, timeout: Long = 0) {
      try {
        NotificationManagerCompat.from(context).notify(
          notificationId,
          NotificationCompat.Builder(context, channel)
            .setSmallIcon(R.drawable.icon_monochrome)
            .setColor(FrogshelfMessagingService.GREEN)
            .setContentTitle(what)
            .setContentText(text)
            .setOnlyAlertOnce(true)
            .setTimeoutAfter(timeout)
            .setAutoCancel(true)
            .build()
        )
      } catch (e: SecurityException) {
      }
    }
    // The server finishes the approval even if this process is stopped before the answer arrives
    show(if (decision == "approve") "Approving..." else "Denying...")
    val pending = goAsync()

    Thread {
      val outcome = try {
        if (broker == null) throw IllegalStateException("Open Frogshelf once first")
        val path = if (kind == "signup") "signups" else "requests"
        val url = "$broker/api/$path/${Uri.encode(id)}/$decision?key=${Uri.encode(key)}"
        // Approving a book request waits for LazyLibrarian to search, which can take a while
        val client = OkHttpClient.Builder().readTimeout(150, TimeUnit.SECONDS).build()
        client.newCall(Request.Builder().url(url).post("{}".toRequestBody("application/json".toMediaType())).build())
          .execute().use { response ->
            when {
              response.isSuccessful -> if (decision == "approve") "Approved" else "Denied"
              response.code == 409 -> "Already decided"
              else -> "Didn't work (HTTP ${response.code}), open Frogshelf to try again"
            }
          }
      } catch (e: Exception) {
        Log.w("FrogshelfActionReceiver", "$decision $kind $id failed", e)
        "Couldn't reach the server, open Frogshelf to try again"
      }

      show(outcome, if (outcome == "Approved" || outcome == "Denied") 4000 else 0)
      pending.finish()
    }.start()
  }
}
