package com.audiobookshelf.app.push

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.audiobookshelf.app.MainActivity
import com.audiobookshelf.app.R
import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage

/**
 * Shows the broker's pushes. They are data-only messages: kind (signup | request | ready), id, title, body, channel,
 * and for admins' signup/request pushes a one-off key that lets the Approve/Deny buttons act without signing in.
 */
class FrogshelfMessagingService : FirebaseMessagingService() {
  companion object {
    const val GREEN = 0xFF16A34A.toInt()

    fun notificationId(kind: String, id: String) = "$kind-$id".hashCode()

    fun ensureChannels(context: Context) {
      val manager = context.getSystemService(NotificationManager::class.java)
      listOf(
        Triple("signups", "Account requests", NotificationManager.IMPORTANCE_HIGH),
        Triple("requests", "Book requests", NotificationManager.IMPORTANCE_HIGH),
        Triple("books", "Your books are ready", NotificationManager.IMPORTANCE_DEFAULT)
      ).forEach { (id, name, importance) -> manager.createNotificationChannel(NotificationChannel(id, name, importance)) }
    }
  }

  override fun onNewToken(token: String) {
    // The app registers its current token with the broker each time it starts, so nothing to do here
  }

  override fun onMessageReceived(message: RemoteMessage) {
    val data = message.data
    val kind = data["kind"] ?: return
    val id = data["id"] ?: return
    ensureChannels(this)

    val openApp = PendingIntent.getActivity(
      this, notificationId(kind, id),
      Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    )
    val builder = NotificationCompat.Builder(this, data["channel"] ?: "books")
      .setSmallIcon(R.drawable.icon_monochrome)
      .setColor(GREEN)
      .setContentTitle(data["title"] ?: "Frogshelf")
      .setContentText(data["body"] ?: "")
      .setStyle(NotificationCompat.BigTextStyle().bigText(data["body"] ?: ""))
      .setContentIntent(openApp)
      .setAutoCancel(true)

    val key = data["key"]
    if (key != null && (kind == "signup" || kind == "request")) {
      builder.addAction(0, "Approve", actionIntent(kind, id, key, "approve"))
      builder.addAction(0, "Deny", actionIntent(kind, id, key, "deny"))
    }
    try {
      NotificationManagerCompat.from(this).notify(notificationId(kind, id), builder.build())
    } catch (e: SecurityException) {
      // Notifications turned off for the app
    }
  }

  private fun actionIntent(kind: String, id: String, key: String, decision: String): PendingIntent {
    val intent = Intent(this, FrogshelfActionReceiver::class.java)
      .putExtra("kind", kind).putExtra("id", id).putExtra("key", key).putExtra("decision", decision)
    return PendingIntent.getBroadcast(
      this, "$kind-$id-$decision".hashCode(), intent,
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    )
  }
}
