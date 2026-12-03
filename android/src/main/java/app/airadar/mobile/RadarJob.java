package app.airadar.mobile;

import android.app.job.JobParameters;
import android.app.job.JobService;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.Looper;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import java.text.DateFormat;
import java.util.Date;
import java.util.HashMap;
import java.util.Map;
import java.util.TimeZone;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.JSONObject;

public class RadarJob extends JobService {
    private static final ExecutorService WORK = Executors.newSingleThreadExecutor();
    private final Map<Integer, AtomicBoolean> running = new HashMap<>();
    private final Handler main = new Handler(Looper.getMainLooper());

    @Override public boolean onStartJob(JobParameters job) {
        boolean manual = job.getJobId() == Schedule.MANUAL;
        if (!manual && job.getJobId() != Schedule.DIGEST) return false;
        SharedPreferences prefs = Schedule.prefs(this);
        if (!manual && !prefs.getBoolean("daily_enabled", false)) return false;
        String keywords = prefs.getString("keywords", "");
        AtomicBoolean cancelled = new AtomicBoolean();
        running.put(job.getJobId(), cancelled);
        WORK.execute(() -> {
            if (cancelled.get()) return;
            String result;
            boolean retry;
            try {
                if (!Python.isStarted()) Python.start(new AndroidPlatform(getApplicationContext()));
                TimeZone zone = TimeZone.getDefault();
                JSONObject config = config(prefs, keywords, manual);
                result = Python.getInstance().getModule("daily").callAttr("run",
                        Schedule.data(this, keywords).getAbsolutePath(),
                        Schedule.data(this, "").getAbsolutePath(), config.toString(), zone.getID(),
                        zone.getOffset(System.currentTimeMillis()) / 1000,
                        manual, cancelled).toString();
                retry = !manual && result.startsWith("今日日报待受理");
            } catch (Exception | LinkageError failure) {
                // Never copy exception URLs or private keys into the activity or logcat.
                result = "运行失败（" + failure.getClass().getSimpleName() + "）";
                retry = !manual;
            }
            String status = result;
            boolean reschedule = retry;
            main.post(() -> {
                if (cancelled.get()) return;
                running.remove(job.getJobId());
                if (!status.equals("等待今日采集时间") && keywords.equals(prefs.getString("keywords", ""))) {
                    prefs.edit().putString(manual ? "search_status" : "status",
                            DateFormat.getDateTimeInstance().format(new Date()) + "　" + status).apply();
                }
                jobFinished(job, reschedule);
            });
        });
        return true;
    }

    private JSONObject config(SharedPreferences prefs, String keywords, boolean manual) throws Exception {
        Credentials credentials = new Credentials(this);
        JSONObject sources = new JSONObject();
        for (String name : Schedule.PLATFORMS) {
            if (!prefs.getBoolean("source_" + name, false)) continue;
            JSONObject source = new JSONObject().put("enabled", true)
                    .put("links", prefs.getString("links_" + name, ""));
            String alias = Schedule.credentialAlias(name);
            if (!alias.isEmpty()) {
                source.put("app_id", prefs.getString(alias + "_id", ""));
                try { source.put("secret", credentials.read(alias)); }
                catch (Exception invalid) { source.put("secret", ""); }
            }
            sources.put(name, source);
        }
        String pushKey = "";
        boolean push = !manual && prefs.getBoolean("daily_push", false);
        if (push) {
            try { pushKey = credentials.read("qmsg"); }
            catch (Exception invalid) { pushKey = ""; }
        }
        return new JSONObject().put("keywords", keywords).put("sources", sources)
                .put("time", prefs.getString("time", "21:00")).put("push_key", pushKey)
                .put("push_requested", push).put("group", prefs.getString("group", ""));
    }

    @Override public boolean onStopJob(JobParameters job) {
        AtomicBoolean flag = running.remove(job.getJobId());
        if (flag != null) flag.set(true);
        return job.getJobId() == Schedule.DIGEST && Schedule.prefs(this).getBoolean("daily_enabled", false);
    }
}
