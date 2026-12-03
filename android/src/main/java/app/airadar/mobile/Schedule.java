package app.airadar.mobile;

import android.app.AlarmManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.content.BroadcastReceiver;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Build;
import java.io.File;
import java.nio.charset.StandardCharsets;
import java.time.LocalTime;
import java.time.ZonedDateTime;
import java.util.UUID;

public class Schedule extends BroadcastReceiver {
    private static final int LEGACY_HOURLY = 1;
    static final int DIGEST = 2, MANUAL = 3;
    static final String[] PLATFORMS = {"B站", "微博", "小红书", "抖音"};

    static String credentialAlias(String platform) {
        if (platform.equals("微博")) return "weibo";
        if (platform.equals("抖音")) return "douyin";
        return "";
    }
    private static final String ALARM = "app.airadar.mobile.DIGEST";

    static SharedPreferences prefs(Context ctx) {
        return ctx.getSharedPreferences("radar", Context.MODE_PRIVATE);
    }

    static File data(Context ctx, String keywords) {
        File root = new File(ctx.getFilesDir(), "data");
        if (keywords.isEmpty()) return root;
        return new File(root, "topics/" + UUID.nameUUIDFromBytes(keywords.getBytes(StandardCharsets.UTF_8)));
    }

    static boolean enqueue(Context ctx, int id) {
        JobInfo.Builder job = new JobInfo.Builder(id, new ComponentName(ctx, RadarJob.class))
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).setMinimumLatency(0);
        JobScheduler jobs = ctx.getSystemService(JobScheduler.class);
        if (jobs.getPendingJob(id) != null) return true;
        return jobs.schedule(job.build()) == JobScheduler.RESULT_SUCCESS;
    }

    private static PendingIntent alarmIntent(Context ctx) {
        Intent intent = new Intent(ctx, Schedule.class).setAction(ALARM);
        return PendingIntent.getBroadcast(ctx, DIGEST, intent, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
    }

    static boolean exact(Context ctx) {
        return Build.VERSION.SDK_INT < 31 || ctx.getSystemService(AlarmManager.class).canScheduleExactAlarms();
    }

    static void arm(Context ctx) {
        LocalTime time = LocalTime.parse(prefs(ctx).getString("time", "21:00"));
        ZonedDateTime now = ZonedDateTime.now();
        ZonedDateTime next = now.toLocalDate().atTime(time).atZone(now.getZone());
        if (!next.isAfter(now)) next = now.toLocalDate().plusDays(1).atTime(time).atZone(now.getZone());
        long millis = next.toInstant().toEpochMilli();
        AlarmManager alarms = ctx.getSystemService(AlarmManager.class);
        PendingIntent intent = alarmIntent(ctx);
        if (exact(ctx)) {
            try {
                alarms.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, millis, intent);
                return;
            } catch (SecurityException revoked) {
                // Permission may change between the check and the call.
            }
        }
        alarms.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, millis, intent);
    }

    static void stop(Context ctx) {
        prefs(ctx).edit().putBoolean("daily_enabled", false).apply();
        ctx.getSystemService(AlarmManager.class).cancel(alarmIntent(ctx));
        JobScheduler jobs = ctx.getSystemService(JobScheduler.class);
        jobs.cancel(LEGACY_HOURLY);
        jobs.cancel(DIGEST);
    }

    @Override public void onReceive(Context ctx, Intent intent) {
        ctx.getSystemService(JobScheduler.class).cancel(LEGACY_HOURLY);
        if (!prefs(ctx).getBoolean("daily_enabled", false)) return;
        arm(ctx);
        enqueue(ctx, DIGEST);
    }
}
