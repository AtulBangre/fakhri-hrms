package com.fakhriitservices.hrms;

import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.os.Build;
import android.os.Bundle;
import android.os.PowerManager;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;

import androidx.annotation.NonNull;
import androidx.core.app.NotificationCompat;

import com.capacitorjs.plugins.pushnotifications.PushNotificationsPlugin;
import com.google.firebase.messaging.FirebaseMessagingService;
import com.google.firebase.messaging.RemoteMessage;

import java.util.Locale;
import java.util.Map;

/**
 * Handles high-priority FCM data messages when the app is in background or killed,
 * displaying the notification and speaking alerts on lock screen via Android TTS.
 */
public class HrmsMessagingService extends FirebaseMessagingService {

    private static final String CHANNEL_VOICE = "hrms_voice_alerts";
    private static final String CHANNEL_DEFAULT = "hrms_default_alerts";

    @Override
    public void onNewToken(@NonNull String token) {
        super.onNewToken(token);
        PushNotificationsPlugin.onNewToken(token);
    }

    @Override
    public void onMessageReceived(@NonNull RemoteMessage remoteMessage) {
        Map<String, String> data = remoteMessage.getData();
        String title = data.get("title");
        String body = data.get("body");
        if (title == null && remoteMessage.getNotification() != null) {
            title = remoteMessage.getNotification().getTitle();
        }
        if (body == null && remoteMessage.getNotification() != null) {
            body = remoteMessage.getNotification().getBody();
        }
        if (title == null || title.isEmpty()) title = "Fakhri HRMS";
        if (body == null) body = "";

        String url = data.get("url");
        String speakText = data.get("speak_text");
        boolean voiceEnabled = !"0".equals(data.get("voice_enabled"));
        int notifId;
        try {
            notifId = data.containsKey("id") ? Integer.parseInt(data.get("id")) : (int) (System.currentTimeMillis() & 0xfffffff);
        } catch (NumberFormatException e) {
            notifId = (int) (System.currentTimeMillis() & 0xfffffff);
        }

        boolean shouldSpeak = voiceEnabled && speakText != null && !speakText.trim().isEmpty() && canSpeakNow();
        showNotification(notifId, title, body, url, shouldSpeak);

        if (shouldSpeak) {
            speakAlert(speakText.trim());
        }
    }

    private boolean canSpeakNow() {
        AudioManager am = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
        if (am == null) return false;
        if (am.getRingerMode() != AudioManager.RINGER_MODE_NORMAL) return false;
        int mode = am.getMode();
        return mode != AudioManager.MODE_IN_CALL && mode != AudioManager.MODE_IN_COMMUNICATION;
    }

    private void ensureChannels(NotificationManager nm) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        if (nm.getNotificationChannel(CHANNEL_VOICE) == null) {
            NotificationChannel voice = new NotificationChannel(
                CHANNEL_VOICE,
                "HRMS Voice Alerts",
                NotificationManager.IMPORTANCE_HIGH
            );
            voice.setDescription("Attendance, leave and payslip voice alerts");
            voice.setSound(null, null);
            voice.enableVibration(true);
            nm.createNotificationChannel(voice);
        }
        if (nm.getNotificationChannel(CHANNEL_DEFAULT) == null) {
            NotificationChannel def = new NotificationChannel(
                CHANNEL_DEFAULT,
                "HRMS Alerts",
                NotificationManager.IMPORTANCE_HIGH
            );
            def.setDescription("General HRMS notifications");
            nm.createNotificationChannel(def);
        }
    }

    private void showNotification(int notifId, String title, String body, String url, boolean silentChannel) {
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) return;
        ensureChannels(nm);

        Intent intent = new Intent(this, MainActivity.class);
        intent.addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        if (url != null && !url.isEmpty()) {
            intent.putExtra("extra_url", url);
        }

        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            flags |= PendingIntent.FLAG_IMMUTABLE;
        }
        PendingIntent pi = PendingIntent.getActivity(this, notifId, intent, flags);

        NotificationCompat.Builder builder = new NotificationCompat.Builder(this, silentChannel ? CHANNEL_VOICE : CHANNEL_DEFAULT)
            .setSmallIcon(R.mipmap.ic_launcher)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(new NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pi);

        nm.notify(notifId, builder.build());
    }

    private void speakAlert(final String text) {
        final PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
        final PowerManager.WakeLock wakeLock = pm != null
            ? pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "FakhriHRMS:VoiceAlert")
            : null;
        if (wakeLock != null) {
            try { wakeLock.acquire(10_000L); } catch (Exception ignored) {}
        }

        final AudioManager am = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
        final AudioFocusRequest focusRequest;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && am != null) {
            focusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
                .setAudioAttributes(new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_NOTIFICATION)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build())
                .build();
            am.requestAudioFocus(focusRequest);
        } else {
            focusRequest = null;
        }

        final TextToSpeech[] holder = new TextToSpeech[1];
        holder[0] = new TextToSpeech(getApplicationContext(), status -> {
            TextToSpeech tts = holder[0];
            if (tts == null) return;
            if (status != TextToSpeech.SUCCESS) {
                cleanup(tts, wakeLock, am, focusRequest);
                return;
            }
            int res = tts.setLanguage(new Locale("en", "IN"));
            if (res == TextToSpeech.LANG_MISSING_DATA || res == TextToSpeech.LANG_NOT_SUPPORTED) {
                tts.setLanguage(Locale.US);
            }
            tts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
                @Override public void onStart(String utteranceId) {}
                @Override public void onDone(String utteranceId) { cleanup(tts, wakeLock, am, focusRequest); }
                @Override public void onError(String utteranceId) { cleanup(tts, wakeLock, am, focusRequest); }
            });
            Bundle params = new Bundle();
            params.putInt(TextToSpeech.Engine.KEY_PARAM_STREAM, AudioManager.STREAM_NOTIFICATION);
            tts.speak(text, TextToSpeech.QUEUE_ADD, params, "hrms_" + System.currentTimeMillis());
        });
    }

    private void cleanup(TextToSpeech tts, PowerManager.WakeLock wakeLock, AudioManager am, AudioFocusRequest focusRequest) {
        try { tts.shutdown(); } catch (Exception ignored) {}
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && am != null && focusRequest != null) {
            try { am.abandonAudioFocusRequest(focusRequest); } catch (Exception ignored) {}
        }
        if (wakeLock != null && wakeLock.isHeld()) {
            try { wakeLock.release(); } catch (Exception ignored) {}
        }
    }
}
