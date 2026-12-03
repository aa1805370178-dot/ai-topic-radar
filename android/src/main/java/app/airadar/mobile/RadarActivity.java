package app.airadar.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.DatePickerDialog;
import android.app.TimePickerDialog;
import android.app.job.JobScheduler;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.text.InputType;
import android.text.util.Linkify;
import android.view.View;
import android.view.inputmethod.InputMethodManager;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.time.LocalDate;
import java.time.LocalTime;
import java.time.ZoneId;
import java.util.Locale;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.TreeSet;

public class RadarActivity extends Activity implements SharedPreferences.OnSharedPreferenceChangeListener {
    private LinearLayout page;
    private EditText key, group, keywords;
    private CheckBox push;
    private final Map<String, CheckBox> enabledSources = new LinkedHashMap<>();
    private final Map<String, EditText> links = new LinkedHashMap<>();
    private final Map<String, EditText> appIds = new LinkedHashMap<>();
    private final Map<String, EditText> appSecrets = new LinkedHashMap<>();
    private TextView status, searchStatus, zone;
    private Button clock, toggle, exact;
    private LocalTime selected;
    private SharedPreferences prefs;
    private Credentials credentials;

    private int dp(int value) { return Math.round(value * getResources().getDisplayMetrics().density); }

    private TextView label(String value, int size) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(size);
        view.setTextColor(0xff233430);
        view.setPadding(0, dp(8), 0, dp(4));
        page.addView(view);
        return view;
    }

    private Button button(String value, View.OnClickListener action) {
        Button button = new Button(this);
        button.setText(value);
        button.setAllCaps(false);
        button.setOnClickListener(action);
        page.addView(button);
        return button;
    }

    private EditText field(String hint, int inputType, String stored) {
        EditText field = new EditText(this);
        field.setSingleLine(true);
        field.setHint(hint);
        field.setInputType(inputType);
        field.setText(stored);
        field.setSaveEnabled(false);
        if (Build.VERSION.SDK_INT >= 26) field.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        page.addView(field);
        return field;
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = Schedule.prefs(this);
        credentials = new Credentials(this);
        migrateCredentials();
        selected = LocalTime.parse(prefs.getString("time", "21:00"));
        ScrollView scroll = new ScrollView(this);
        scroll.setFitsSystemWindows(true);
        scroll.setBackgroundColor(0xfff4f7f4);
        page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(dp(22), dp(16), dp(22), dp(28));
        page.setFocusableInTouchMode(true);
        scroll.addView(page);
        setContentView(scroll);
        label("AI 热点雷达", 30).setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        label("发现热点", 20).setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        keywords = field("关注词可选，最多 3 个，用逗号分隔", InputType.TYPE_CLASS_TEXT,
                prefs.getString("keywords", "").replace("\n", "，"));
        label("自动找近期新发、评论增长和热榜变化。留空关注词可看启用平台的全站候选。", 14);
        button("立即发现热点", v -> {
            if (!saveSettings(true)) return;
            ((InputMethodManager) getSystemService(Context.INPUT_METHOD_SERVICE))
                    .hideSoftInputFromWindow(keywords.getWindowToken(), 0);
            if (Schedule.enqueue(this, Schedule.MANUAL)) {
                prefs.edit().putString("search_status", "采集已排队，完成后可查看今日日报").apply();
            } else {
                prefs.edit().putString("search_status", "系统暂时无法安排采集").apply();
            }
        });
        searchStatus = label("", 14);
        button("查看今日日报", v -> report(LocalDate.now()));
        button("按日期查看日报", v -> {
            LocalDate today = LocalDate.now();
            new DatePickerDialog(this, (picker, y, m, d) -> report(LocalDate.of(y, m + 1, d)),
                    today.getYear(), today.getMonthValue() - 1, today.getDayOfMonth()).show();
        });
        status = label("", 15);
        zone = label("", 15);
        clock = button("", v -> new TimePickerDialog(this, (picker, h, m) -> {
            selected = LocalTime.of(h, m);
            render();
        }, selected.getHour(), selected.getMinute(), true).show());

        label("数据源", 20).setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        for (String platform : Schedule.PLATFORMS) {
            boolean defaultEnabled = platform.equals("B站") && !prefs.contains("source_" + platform);
            enabledSources.put(platform, checkbox("启用" + platform, prefs.getBoolean("source_" + platform, defaultEnabled)));
            String alias = Schedule.credentialAlias(platform);
            if (!alias.isEmpty()) {
                String idLabel = platform.equals("微博") ? "App ID" : "Client Key";
                appIds.put(platform, field(
                        platform + " " + idLabel + "（可选）",
                        InputType.TYPE_CLASS_TEXT,
                        prefs.getString(alias + "_id", "")));
                appSecrets.put(platform, secretField(secretLabel(platform) + "（可选）", alias));
                button("清除" + platform + "凭证",
                        v -> clearCredential(alias, appSecrets.get(platform), platform));
            }
        }
        button("补充回访链接（可选）", v -> {
            boolean show = links.values().iterator().next().getVisibility() == View.GONE;
            for (EditText input : links.values()) input.setVisibility(show ? View.VISIBLE : View.GONE);
        });
        for (String platform : Schedule.PLATFORMS) {
            EditText input = field(platform + "完整链接，最多 5 个，用空格分隔", InputType.TYPE_CLASS_TEXT,
                    prefs.getString("links_" + platform, ""));
            input.setVisibility(View.GONE);
            links.put(platform, input);
        }
        label("QQ 推送", 20).setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        push = checkbox("推送每日简报到 QQ", prefs.getBoolean("daily_push", false));
        key = secretField("Qmsg API Key", "qmsg");
        group = field("群号（留空发给已绑定的个人 QQ）", InputType.TYPE_CLASS_NUMBER, prefs.getString("group", ""));
        button("清除 QQ 凭证", v -> clearCredential("qmsg", key, null));
        button("打开 Qmsg 绑定说明", v -> startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse("https://qmsg.zendee.cn/docs"))));
        toggle = button("", v -> enable());
        button("停止自动采集和推送", v -> {
            Schedule.stop(this);
            render();
        });
        exact = button("允许按所选分钟唤醒", v -> {
            if (Build.VERSION.SDK_INT >= 31) {
                Intent request = new Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM,
                        Uri.parse("package:" + getPackageName()));
                try { startActivity(request); }
                catch (android.content.ActivityNotFoundException e) { toast("可在系统设置的「闹钟和提醒」中调整"); }
            }
        });
        button("第三方许可", v -> licenses());
        render();
    }

    private String time() {
        return String.format(Locale.ROOT, "%02d:%02d", selected.getHour(), selected.getMinute());
    }

    private String selectedKeywords() {
        TreeSet<String> terms = new TreeSet<>();
        for (String term : keywords.getText().toString().split("[,，、;；\\r\\n]+")) {
            String cleaned = term.trim().replaceAll("\\s+", " ").toLowerCase(Locale.ROOT);
            if (cleaned.length() > 60) { keywords.setError("单个关键词最多 60 字"); return null; }
            if (!cleaned.isEmpty()) terms.add(cleaned);
        }
        if (terms.size() > 3) { keywords.setError("最多填写 3 个关键词"); return null; }
        return String.join("\n", terms);
    }

    private CheckBox checkbox(String title, boolean checked) {
        CheckBox box = new CheckBox(this);
        box.setText(title);
        box.setChecked(checked);
        page.addView(box);
        return box;
    }

    private EditText secretField(String title, String name) {
        return field(title + (credentials.contains(name) ? "（已保存，留空沿用）" : ""),
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD, "");
    }

    private void migrateCredentials() {
        if (!prefs.getBoolean("daily_setup_migrated", false)) {
            prefs.edit().remove("search_token").remove("hourly_search").remove("search_status").remove("status")
                    .putBoolean("daily_setup_migrated", true).apply();
        }
        String previous = prefs.getString("key", "");
        try {
            if (!previous.isEmpty() && !credentials.contains("qmsg")) credentials.save("qmsg", previous);
            prefs.edit().remove("key").apply();
        } catch (Exception failure) { toast("旧凭证尚未迁移，下次打开应用时重试"); }
    }

    private String secretLabel(String platform) {
        return platform + (platform.equals("微博") ? " App Secret" : " Client Secret");
    }

    private void clearCredential(String name, EditText input, String platform) {
        JobScheduler jobs = getSystemService(JobScheduler.class);
        jobs.cancel(Schedule.DIGEST);
        jobs.cancel(Schedule.MANUAL);
        try {
            credentials.clear(name);
            input.setText("");
            input.setHint(platform == null ? "Qmsg API Key" : secretLabel(platform) + "（可选）");
            if (name.equals("qmsg")) {
                push.setChecked(false);
                prefs.edit().putBoolean("daily_push", false).apply();
            } else {
                appIds.get(platform).setText("");
                prefs.edit().remove(name + "_id").apply();
            }
            if (prefs.getBoolean("daily_enabled", false)) {
                Schedule.enqueue(this, Schedule.DIGEST);
            }
            toast("凭证已清除");
        } catch (Exception failure) {
            toast("无法清除凭证");
        }
    }

    private boolean saveSettings(boolean manual) {
        String terms = selectedKeywords();
        if (terms == null) return false;
        if (enabledSources.values().stream().noneMatch(CheckBox::isChecked)) {
            toast("请先启用至少一个数据源");
            return false;
        }
        String qmsg = key.getText().toString().trim();
        String number = group.getText().toString().trim();
        for (String platform : appIds.keySet()) {
            if (!enabledSources.get(platform).isChecked()) continue;

            String alias = Schedule.credentialAlias(platform);
            EditText idInput = appIds.get(platform);
            EditText secretInput = appSecrets.get(platform);
            String id = idInput.getText().toString().trim();
            String secret = secretInput.getText().toString().trim();

            if (id.isEmpty() && !secret.isEmpty()) {
                idInput.setError("填写密钥时请同时填写应用标识");
                return false;
            }
            if (!id.isEmpty() && secret.isEmpty()
                    && (!id.equals(prefs.getString(alias + "_id", "")) || !credentials.contains(alias))) {
                secretInput.setError("填写应用标识时请同时填写密钥");
                return false;
            }
        }
        if (!manual && push.isChecked() && qmsg.isEmpty() && !credentials.contains("qmsg")) {
            key.setError("开启推送需填写 Qmsg API Key");
            return false;
        }
        if (!manual && push.isChecked() && !number.isEmpty() && !number.matches("[0-9]+")) {
            group.setError("请输入数字群号");
            return false;
        }
        for (EditText input : links.values()) {
            if (input.getText().toString().trim().split("\\s+").length > 5) {
                input.setError("每站最多填写 5 个作品链接");
                return false;
            }
        }
        JobScheduler jobs = getSystemService(JobScheduler.class);
        jobs.cancel(Schedule.MANUAL);
        if (!manual) jobs.cancel(Schedule.DIGEST);
        SharedPreferences.Editor editor = prefs.edit().putString("keywords", terms);
        try {
            for (String platform : appIds.keySet()) {
                String alias = Schedule.credentialAlias(platform);
                String id = appIds.get(platform).getText().toString().trim();
                EditText input = appSecrets.get(platform);
                String secret = input.getText().toString().trim();

                if (id.isEmpty() && secret.isEmpty()) {
                    if (credentials.contains(alias)) {
                        credentials.clear(alias);
                    }
                    editor.remove(alias + "_id");
                    input.setHint(secretLabel(platform) + "（可选）");
                    continue;
                }

                if (!enabledSources.get(platform).isChecked()) continue;
                if (!secret.isEmpty()) {
                    credentials.save(alias, secret);
                    input.setText("");
                    input.setHint(secretLabel(platform) + "（可选，已保存，留空沿用）");
                }
                editor.putString(alias + "_id", id);
            }
            if (!manual && !qmsg.isEmpty()) credentials.save("qmsg", qmsg);
        } catch (Exception failure) { toast("无法加密保存凭证"); return false; }
        if (!manual && !qmsg.isEmpty()) {
            key.setText("");
            key.setHint("Qmsg API Key（已保存，留空沿用）");
        }
        for (String platform : Schedule.PLATFORMS) {
            editor.putBoolean("source_" + platform, enabledSources.get(platform).isChecked());
            editor.putString("links_" + platform, links.get(platform).getText().toString().trim());
        }
        if (!manual) editor.putString("group", number).putString("time", time())
                .putBoolean("daily_push", push.isChecked()).putBoolean("daily_enabled", true);
        editor.apply();
        return true;
    }

    private void enable() {
        if (!saveSettings(false)) return;
        Schedule.arm(this);
        if (Schedule.enqueue(this, Schedule.DIGEST)) {
            toast("已保存，每天 " + time() + (push.isChecked() ? " 采集并推送" : " 采集到本机"));
        } else {
            toast("设置已保存，当前网络任务暂未排队");
        }
        render();
    }

    private void render() {
        boolean enabled = prefs.getBoolean("daily_enabled", false);
        String last = prefs.getString("status", "");
        status.setText((enabled ? "自动采集已开启" : "自动采集已停止") + (last.isEmpty() ? "" : "\n" + last));
        String lastSearch = prefs.getString("search_status", "");
        searchStatus.setText(lastSearch);
        searchStatus.setVisibility(lastSearch.isEmpty() ? View.GONE : View.VISIBLE);
        zone.setText("手机时区　" + ZoneId.systemDefault().getId());
        clock.setText("每日采集时间　" + time());
        toggle.setText(enabled ? "保存设置" : "保存并启动");
        exact.setVisibility(Schedule.exact(this) ? View.GONE : View.VISIBLE);
    }

    private void toast(String text) { Toast.makeText(this, text, Toast.LENGTH_SHORT).show(); }

    private void report(LocalDate day) {
        File directory = Schedule.data(this, prefs.getString("keywords", ""));
        File file = new File(directory, "每日采集/" + day + ".md");
        if (!file.isFile()) file = new File(directory, "日报/" + day + ".md");
        if (!file.isFile()) { toast("还没有生成这份报告"); return; }
        try {
            showText(day + " 日报", new String(Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8));
        } catch (IOException e) { toast("无法读取报告"); }
    }

    private void showText(String title, String body) {
        TextView view = new TextView(this);
        view.setPadding(dp(18), dp(12), dp(18), dp(12));
        view.setTextIsSelectable(true);
        view.setText(body);
        Linkify.addLinks(view, Linkify.WEB_URLS);
        ScrollView container = new ScrollView(this);
        container.addView(view);
        new AlertDialog.Builder(this).setTitle(title).setView(container).setPositiveButton("关闭", null).show();
    }

    private void licenses() {
        try {
            String[] files = getAssets().list("licenses");
            new AlertDialog.Builder(this).setTitle("第三方许可").setItems(files, (dialog, index) -> {
                try (java.util.Scanner reader = new java.util.Scanner(getAssets().open("licenses/" + files[index]), "UTF-8")) {
                    reader.useDelimiter("\\A");
                    showText(files[index], reader.hasNext() ? reader.next() : "");
                } catch (IOException e) { toast("无法打开许可"); }
            }).show();
        } catch (IOException e) { toast("无法读取许可列表"); }
    }

    @Override public void onSharedPreferenceChanged(SharedPreferences store, String name) { render(); }
    @Override protected void onResume() {
        super.onResume();
        prefs.registerOnSharedPreferenceChangeListener(this);
        if (prefs.getBoolean("daily_enabled", false)) {
            Schedule.arm(this);
            Schedule.enqueue(this, Schedule.DIGEST);
        }
        render();
    }
    @Override protected void onPause() {
        prefs.unregisterOnSharedPreferenceChangeListener(this);
        super.onPause();
    }
}
