package app.airadar.mobile;

import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Typeface;
import android.net.Uri;
import android.view.View;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Spinner;
import android.widget.TextView;
import android.widget.Toast;
import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.text.DateFormat;
import java.util.Date;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

final class SearchResults implements AdapterView.OnItemSelectedListener {
    private static final String[] PLATFORMS = {"全部平台", "B站", "微博", "抖音", "小红书"};
    private final RadarActivity activity;
    private final String terms;
    private final String[] queries;
    private JSONObject snapshot = new JSONObject();
    private Spinner querySelector, platformSelector;
    private LinearLayout results;
    private ScrollView scroll;

    SearchResults(RadarActivity activity, String terms) {
        this.activity = activity;
        this.terms = terms;
        queries = terms.split("\n");
    }

    void show() {
        File file = new File(Schedule.data(activity, terms), "搜索结果.json");
        if (file.isFile()) {
            try {
                snapshot = new JSONObject(new String(Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8));
            } catch (IOException | JSONException e) {
                Toast.makeText(activity, "无法读取上次结果，可重新搜索", Toast.LENGTH_SHORT).show();
            }
        }
        LinearLayout layout = new LinearLayout(activity);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setPadding(dp(16), dp(4), dp(16), 0);
        querySelector = selector(layout, queries, "筛选关键词");
        platformSelector = selector(layout, PLATFORMS, "筛选平台");
        scroll = new ScrollView(activity);
        results = new LinearLayout(activity);
        results.setOrientation(LinearLayout.VERTICAL);
        scroll.addView(results);
        layout.addView(scroll, new LinearLayout.LayoutParams(-1, -2));
        render();
        new AlertDialog.Builder(activity).setTitle("聚合搜索结果").setView(layout)
                .setPositiveButton("关闭", null).show();
    }

    private Spinner selector(LinearLayout layout, String[] values, String description) {
        Spinner spinner = new Spinner(activity);
        spinner.setContentDescription(description);
        ArrayAdapter<String> adapter = new ArrayAdapter<>(activity, android.R.layout.simple_spinner_item, values);
        adapter.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item);
        spinner.setAdapter(adapter);
        spinner.setMinimumHeight(dp(48));
        spinner.setOnItemSelectedListener(this);
        layout.addView(spinner);
        return spinner;
    }

    private void render() {
        results.removeAllViews();
        String query = (String) querySelector.getSelectedItem();
        String filter = (String) platformSelector.getSelectedItem();
        JSONObject data = child(child(snapshot, "queries"), query);
        long time = snapshot.optLong("time");
        text(time > 0 ? "搜索时间 " + formatTime(time) : "尚无这组关键词的结果，可点击立即搜索。", false);
        if (time > 0) {
            text("平台作品", true);
            JSONObject platforms = child(data, "platforms");
            for (int i = 1; i < PLATFORMS.length; i++) {
                String platform = PLATFORMS[i];
                if (!visible(platform, filter)) continue;
                JSONObject source = child(platforms, platform);
                text(platform + " · " + source.optString("status"), false);
                JSONArray works = source.optJSONArray("works");
                for (int j = 0; works != null && j < works.length(); j++) {
                    JSONObject work = works.optJSONObject(j);
                    String detail = work.isNull("comments") ? "" : "\n" + work.optString("comments") + " 条评论";
                    link(work.optString("title") + detail, work.optString("url"));
                }
            }
            text("公开热榜", true);
            JSONArray hits = data.optJSONArray("boards");
            boolean matched = false;
            for (int i = 0; hits != null && i < hits.length(); i++) {
                JSONObject hit = hits.optJSONObject(i);
                String platform = hit.optString("platform");
                if (!visible(platform, filter)) continue;
                link(hit.optString("title") + "\n" + platform + " · 第 " + hit.optInt("rank") + " 名 · "
                        + formatTime(hit.optLong("time")), hit.optString("url"));
                matched = true;
            }
            if (!matched) text("B站".equals(filter) ? "B 站暂未接入公开热榜。" : "可用热榜快照中暂无匹配词条。", false);
            JSONArray health = snapshot.optJSONArray("board_status");
            for (int i = 0; !"B站".equals(filter) && health != null && i < health.length(); i++) {
                String value = health.optString(i);
                if ("全部平台".equals(filter) || value.startsWith(filter) || value.startsWith("三平台")) {
                    text(value.contains("热榜命中") && queries.length > 1 ? "全部关键词合计 · " + value : value, false);
                }
            }
        }
        text("在原站搜索同一个词", true);
        for (int i = 1; i < PLATFORMS.length; i++) {
            String platform = PLATFORMS[i];
            if (visible(platform, filter)) link(platform + " · " + query, searchUrl(platform, query));
        }
        scroll.scrollTo(0, 0);
    }

    private static JSONObject child(JSONObject parent, String key) {
        JSONObject data = parent.optJSONObject(key);
        return data == null ? new JSONObject() : data;
    }

    private static boolean visible(String platform, String filter) {
        return "全部平台".equals(filter) || platform.equals(filter);
    }

    private static String searchUrl(String platform, String query) {
        String term = Uri.encode(query);
        return switch (platform) {
            case "B站" -> "https://search.bilibili.com/all?keyword=" + term;
            case "微博" -> "https://s.weibo.com/weibo?q=" + term;
            case "抖音" -> "https://www.douyin.com/search/" + term;
            case "小红书" -> "https://www.xiaohongshu.com/search_result?keyword=" + term;
            default -> throw new IllegalArgumentException(platform);
        };
    }

    private static String formatTime(long seconds) {
        return DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT).format(new Date(seconds * 1000));
    }

    private int dp(int value) { return Math.round(value * activity.getResources().getDisplayMetrics().density); }

    private void text(String value, boolean heading) {
        TextView view = new TextView(activity);
        view.setText(value);
        view.setTextSize(heading ? 17 : 14);
        if (heading) view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        view.setPadding(dp(4), dp(heading ? 12 : 4), dp(4), dp(4));
        results.addView(view);
    }

    private void link(String title, String url) {
        Uri uri = Uri.parse(url);
        if (!("https".equals(uri.getScheme()) || "http".equals(uri.getScheme())) || uri.getHost() == null) return;
        Button button = new Button(activity);
        button.setAllCaps(false);
        button.setText(title);
        button.setOnClickListener(v -> {
            try { activity.startActivity(new Intent(Intent.ACTION_VIEW, uri)); }
            catch (ActivityNotFoundException e) { Toast.makeText(activity, "手机上没有可打开此链接的应用", Toast.LENGTH_SHORT).show(); }
        });
        results.addView(button, new LinearLayout.LayoutParams(-1, -2));
    }

    @Override public void onItemSelected(AdapterView<?> parent, View view, int position, long id) {
        if (results != null) render();
    }

    @Override public void onNothingSelected(AdapterView<?> parent) { }
}
