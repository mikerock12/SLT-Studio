package br.com.smellsliketech.aihub;

import android.content.Context;
import com.google.android.gms.auth.api.identity.AuthorizationRequest;
import com.google.android.gms.auth.api.identity.AuthorizationResult;
import com.google.android.gms.common.api.Scope;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Map;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.TimeZone;
import java.util.UUID;

/** Sincronização não controlada pelo modelo. A autorização usa o pacote e a assinatura do APK. */
final class GoogleSync {
    private static final String USERINFO_URI = "https://openidconnect.googleapis.com/v1/userinfo";
    private static final String FILES_URI = "https://www.googleapis.com/drive/v3/files";
    private static final String UPLOAD_URI = "https://www.googleapis.com/upload/drive/v3/files";
    private static final String DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.appdata";
    private static final String EMAIL_SCOPE = "https://www.googleapis.com/auth/userinfo.email";
    private static final int MAX_COMMANDS = 50;

    private final Map<String, String> ids = new HashMap<>();
    private volatile String access;
    private volatile String masked = "";
    private volatile boolean paused;
    private String channel = "";
    private String lastAcknowledgment = "";
    private final boolean configured;

    GoogleSync(Context context) {
        boolean enabled = false;
        try (InputStream in = context.getAssets().open("studio.json")) {
            JSONObject doc = new JSONObject(new String(readAll(in), StandardCharsets.UTF_8).replace("\uFEFF", ""));
            enabled = doc.optBoolean("android_oauth", false);
        } catch (Exception ignored) {}
        configured = enabled;
    }

    boolean configured() { return configured; }
    boolean signedIn() { return access != null; }
    String emailMasked() { return masked; }

    AuthorizationRequest request() {
        if (!configured) throw new IllegalStateException();
        return AuthorizationRequest.builder().setOptOutIncludingGrantedScopes(true)
                .setRequestedScopes(Arrays.asList(new Scope("openid"), new Scope(EMAIL_SCOPE),
                        new Scope(DRIVE_SCOPE))).build();
    }

    synchronized void login(AuthorizationResult result) throws Exception {
        HashSet<String> scopes = new HashSet<>(result.getGrantedScopes());
        if (scopes.remove("email")) scopes.add(EMAIL_SCOPE);
        if (!scopes.equals(new HashSet<>(Arrays.asList("openid", EMAIL_SCOPE, DRIVE_SCOPE)))
                || result.getAccessToken() == null) throw new Exception("Permissões inesperadas.");
        logout();
        HttpURLConnection c = (HttpURLConnection) new URL(USERINFO_URI).openConnection();
        c.setInstanceFollowRedirects(false);
        c.setConnectTimeout(15000);
        c.setReadTimeout(20000);
        c.setRequestProperty("Authorization", "Bearer " + result.getAccessToken());
        if (c.getResponseCode() != 200) throw new Exception("Não foi possível verificar a conta.");
        String email = new JSONObject(new String(readAll(c.getInputStream()), StandardCharsets.UTF_8)).getString("email");
        int at = email.indexOf('@');
        masked = at > 0 ? email.charAt(0) + "***" + email.substring(at) : "";
        access = result.getAccessToken();
    }

    synchronized void logout() {
        access = null;
        masked = "";
        ids.clear();
        channel = "";
        lastAcknowledgment = "";
        paused = false;
    }

    private String token() throws Exception {
        if (!signedIn()) throw new Exception("Entre com a conta Google no app.");
        if (paused) throw new Exception("Sincronização pausada. Confira o acesso e a cota gratuita do Drive antes de sair e entrar de novo.");
        return access;
    }

    private int status(HttpURLConnection c) throws Exception {
        int code = c.getResponseCode();
        if (code == 401 || code == 402 || code == 403 || code == 429) {
            paused = true;
            token();
        }
        return code;
    }

    // --- Estado e pedidos ----------------------------------------------------------------

    /** Grava o estado do celular e devolve o do PC (ou null se o PC nunca gravou). */
    synchronized JSONObject tick(JSONObject state) throws Exception {
        state.put("device", "android").put("updated_at", nowIso());
        if (!state.has("online")) state.put("online", true);
        write("device-android.json", state.toString());
        String pc = read("device-pc.json");
        JSONObject result = pc == null ? null : new JSONObject(pc);
        channel = result == null ? "" : result.optString("channel", "");
        if (!channel.isEmpty()) {
            JSONArray acks = result.optJSONArray("acks");
            String latest = acks == null ? "" : acks.optString(acks.length() - 1, "");
            String marker = channel + ":" + latest;
            if (!marker.equals(lastAcknowledgment)) {
                clearDelivered(acks);
                lastAcknowledgment = marker;
            }
        }
        return result;
    }

    synchronized String chats() throws Exception { return read("chats-pc.json"); }

    private void clearDelivered(JSONArray acks) throws Exception {
        String existing = read("commands-pc.json");
        if (existing == null) return;
        JSONArray commands = new JSONArray(existing);
        HashSet<String> done = new HashSet<>();
        if (acks != null) {
            for (int i = 0; i < acks.length(); i++) done.add(acks.optString(i));
        }
        JSONArray keep = new JSONArray();
        for (int i = 0; i < commands.length(); i++) {
            JSONObject cmd = commands.optJSONObject(i);
            if (cmd != null && channel.equals(cmd.optString("channel")) && !done.contains(cmd.optString("id"))) {
                keep.put(cmd);
            }
        }
        if (keep.length() != commands.length()) write("commands-pc.json", keep.toString());
    }

    synchronized String sendCommand(String action, JSONObject args) throws Exception {
        if (channel.isEmpty()) throw new Exception("Aguarde o PC ligar a sincronização.");
        String id = "cmd-" + UUID.randomUUID().toString().replace("-", "").substring(0, 20);
        String existing = read("commands-pc.json");
        JSONArray list = existing == null ? new JSONArray() : new JSONArray(existing);
        JSONArray kept = new JSONArray();
        for (int i = Math.max(0, list.length() - (MAX_COMMANDS - 1)); i < list.length(); i++) {
            JSONObject cmd = list.optJSONObject(i);
            if (cmd != null && channel.equals(cmd.optString("channel"))) kept.put(cmd);
        }
        kept.put(new JSONObject().put("id", id).put("action", action).put("args", args)
                .put("channel", channel).put("created_at", nowIso()));
        write("commands-pc.json", kept.toString());
        return id;
    }

    // --- Drive appDataFolder -------------------------------------------------------------

    private String findId(String name) throws Exception {
        String cached = ids.get(name);
        if (cached != null) return cached;
        String q = enc("name = '" + name + "' and trashed = false");
        JSONObject r = getJson(FILES_URI + "?spaces=appDataFolder&fields=files(id,name)&pageSize=10&q=" + q);
        JSONArray files = r.optJSONArray("files");
        if (files == null || files.length() == 0) return null;
        String id = files.getJSONObject(0).getString("id");
        ids.put(name, id);
        return id;
    }

    String read(String name) throws Exception {
        String id = findId(name);
        if (id == null) return null;
        HttpURLConnection c = open(FILES_URI + "/" + id + "?alt=media", "GET");
        int code = status(c);
        if (code == 404) {
            ids.remove(name);
            return null;
        }
        if (code != 200) throw new Exception("Drive respondeu " + code);
        return new String(readAll(c.getInputStream()), StandardCharsets.UTF_8);
    }

    void write(String name, String json) throws Exception {
        byte[] body = json.getBytes(StandardCharsets.UTF_8);
        String id = findId(name);
        if (id != null) {
            HttpURLConnection c = open(UPLOAD_URI + "/" + id + "?uploadType=media", "PATCH");
            c.setRequestProperty("Content-Type", "application/json");
            send(c, body);
            int code = status(c);
            if (code / 100 == 2) return;
            if (code != 404) throw new Exception("Drive respondeu " + code);
            ids.remove(name);
        }
        String boundary = "slt" + UUID.randomUUID().toString().replace("-", "");
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        out.write(("--" + boundary + "\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n").getBytes(StandardCharsets.UTF_8));
        out.write(new JSONObject().put("name", name).put("parents", new JSONArray().put("appDataFolder")).toString()
                .getBytes(StandardCharsets.UTF_8));
        out.write(("\r\n--" + boundary + "\r\nContent-Type: application/json\r\n\r\n").getBytes(StandardCharsets.UTF_8));
        out.write(body);
        out.write(("\r\n--" + boundary + "--").getBytes(StandardCharsets.UTF_8));
        HttpURLConnection c = open(UPLOAD_URI + "?uploadType=multipart&fields=id", "POST");
        c.setRequestProperty("Content-Type", "multipart/related; boundary=" + boundary);
        send(c, out.toByteArray());
        int code = status(c);
        if (code / 100 != 2) throw new Exception("Drive respondeu " + code);
        String newId = new JSONObject(new String(readAll(c.getInputStream()), StandardCharsets.UTF_8)).getString("id");
        ids.put(name, newId);
    }

    // --- HTTP ---------------------------------------------------------------------------

    private HttpURLConnection open(String url, String method) throws Exception {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(15000);
        c.setReadTimeout(20000);
        c.setInstanceFollowRedirects(false);
        if ("PATCH".equals(method)) {
            c.setRequestMethod("POST");
            c.setRequestProperty("X-HTTP-Method-Override", "PATCH");
        } else {
            c.setRequestMethod(method);
        }
        c.setRequestProperty("Authorization", "Bearer " + token());
        return c;
    }

    private JSONObject getJson(String url) throws Exception {
        HttpURLConnection c = open(url, "GET");
        int code = status(c);
        if (code != 200) throw new Exception("Drive respondeu " + code);
        return new JSONObject(new String(readAll(c.getInputStream()), StandardCharsets.UTF_8));
    }

    private static void send(HttpURLConnection c, byte[] body) throws Exception {
        c.setDoOutput(true);
        c.setFixedLengthStreamingMode(body.length);
        try (OutputStream os = c.getOutputStream()) {
            os.write(body);
        }
    }

    private static byte[] readAll(InputStream in) throws Exception {
        if (in == null) return new byte[0];
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int n;
        while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
        return out.toByteArray();
    }

    private static String enc(String s) throws Exception {
        return URLEncoder.encode(s, "UTF-8");
    }

    static String nowIso() {
        SimpleDateFormat f = new SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", Locale.US);
        f.setTimeZone(TimeZone.getTimeZone("UTC"));
        return f.format(new Date());
    }

}
