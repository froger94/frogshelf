package com.audiobookshelf.app.push

import android.Manifest
import android.content.Context
import android.os.Build
import com.getcapacitor.JSObject
import com.getcapacitor.PermissionState
import com.getcapacitor.Plugin
import com.getcapacitor.PluginCall
import com.getcapacitor.PluginMethod
import com.getcapacitor.annotation.CapacitorPlugin
import com.getcapacitor.annotation.Permission
import com.getcapacitor.annotation.PermissionCallback
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging

/**
 * Frogshelf push notifications (Firebase Cloud Messaging).
 * The web side asks for permission, gets this device's token and registers it with the Frogshelf broker.
 * The broker's address is kept here too, so notification buttons (Approve/Deny) can reach it with the app closed.
 */
@CapacitorPlugin(
  name = "FrogshelfPush",
  permissions = [Permission(alias = "notifications", strings = [Manifest.permission.POST_NOTIFICATIONS])]
)
class FrogshelfPush : Plugin() {
  companion object {
    private const val PREFS = "frogshelf_push"

    fun brokerUrl(context: Context): String? =
      context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString("brokerUrl", null)
  }

  /** { available: boolean, token?: string } - available is false when the app was built without Firebase */
  @PluginMethod
  fun getToken(call: PluginCall) {
    if (FirebaseApp.getApps(context).isEmpty()) {
      call.resolve(JSObject().put("available", false))
      return
    }
    FirebaseMessaging.getInstance().token.addOnCompleteListener { task ->
      if (task.isSuccessful && task.result != null) {
        call.resolve(JSObject().put("available", true).put("token", task.result))
      } else {
        call.reject("Could not get a push token: ${task.exception?.message}")
      }
    }
  }

  @PluginMethod
  fun setBroker(call: PluginCall) {
    context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
      .putString("brokerUrl", call.getString("url")).apply()
    call.resolve()
  }

  /** { granted: boolean } - asks once on Android 13+, earlier versions don't need asking */
  @PluginMethod
  fun requestPermission(call: PluginCall) {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU || getPermissionState("notifications") == PermissionState.GRANTED) {
      call.resolve(JSObject().put("granted", true))
      return
    }
    requestPermissionForAlias("notifications", call, "permissionResult")
  }

  @PermissionCallback
  private fun permissionResult(call: PluginCall) {
    call.resolve(JSObject().put("granted", getPermissionState("notifications") == PermissionState.GRANTED))
  }
}
