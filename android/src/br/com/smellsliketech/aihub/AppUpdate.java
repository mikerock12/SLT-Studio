package br.com.smellsliketech.aihub;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

import org.json.JSONObject;

/**
 * Sobre: consulta a versão publicada no portal de apps da Smells Like Tech.
 * No Android a instalação é manual: o app só abre a página de download do portal.
 */
final class AppUpdate {
    static final String ENDPOINT = "https://softwares.smellsliketech.com.br/api/releases/slt-studio-android";
    static final String PAGE = "https://softwares.smellsliketech.com.br/apps/slt-studio/#downloads";
    private static final int MAX_METADATA = 64 * 1024;

    private AppUpdate() {}

    /** Devolve {latest, available, notes}; lança erro com mensagem em português. */
    static JSONObject check(String currentVersion) throws Exception {
        HttpURLConnection c = (HttpURLConnection) new URL(ENDPOINT).openConnection();
        c.setInstanceFollowRedirects(false);
        c.setConnectTimeout(15000);
        c.setReadTimeout(20000);
        c.setRequestProperty("Accept", "application/json");
        int code = c.getResponseCode();
        if (code != 200) throw new Exception("O portal respondeu " + code + ".");
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        try (InputStream in = c.getInputStream()) {
            byte[] buf = new byte[8192];
            for (int n; (n = in.read(buf)) > 0; ) {
                out.write(buf, 0, n);
                if (out.size() > MAX_METADATA) throw new Exception("Resposta do portal grande demais.");
            }
        }
        JSONObject doc = new JSONObject(new String(out.toByteArray(), StandardCharsets.UTF_8));
        String latest = doc.optString("version", "").replaceFirst("^v", "");
        if (!latest.matches("\\d+(\\.\\d+){0,3}")) throw new Exception("O portal não informou uma versão válida.");
        String notes = doc.optString("notes", "");
        if (notes.length() > 4000) notes = notes.substring(0, 4000);
        return new JSONObject().put("latest", latest).put("available", newer(latest, currentVersion)).put("notes", notes);
    }

    static boolean newer(String a, String b) {
        String[] x = a.split("\\."), y = b.replaceFirst("^v", "").split("\\.");
        for (int i = 0; i < Math.max(x.length, y.length); i++) {
            int p = i < x.length ? parse(x[i]) : 0, q = i < y.length ? parse(y[i]) : 0;
            if (p != q) return p > q;
        }
        return false;
    }

    private static int parse(String s) {
        try { return Integer.parseInt(s.replaceAll("\\D.*$", "")); } catch (NumberFormatException e) { return 0; }
    }
}
