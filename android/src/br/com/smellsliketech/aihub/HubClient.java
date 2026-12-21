package br.com.smellsliketech.aihub;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.cert.Certificate;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.Locale;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/**
 * HTTPS para o Studio do PC na rede local.
 *
 * O certificado do PC é autoassinado. No pareamento, a impressão SHA-256 vista
 * nesta mesma conexão entra na prova HMAC do código; depois ela é fixada e toda
 * conexão com outro certificado é recusada antes de enviar o token.
 */
final class HubClient {
    static final class Result {
        final int status;
        final byte[] body;
        final String type;

        Result(int status, byte[] body, String type) {
            this.status = status;
            this.body = body;
            this.type = type;
        }

        String text() { return new String(body, StandardCharsets.UTF_8); }
    }

    static final int MAX_BODY = 64 * 1024 * 1024;
    private static final String ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

    /** Aceita somente o certificado fixado (pinned != null) ou registra o visto (pareamento). */
    private static final class PinTrust implements X509TrustManager {
        final String pinned;
        String seen;

        PinTrust(String pinned) { this.pinned = pinned; }

        @Override public void checkClientTrusted(X509Certificate[] chain, String auth) throws CertificateException {
            throw new CertificateException("não suportado");
        }

        @Override public void checkServerTrusted(X509Certificate[] chain, String auth) throws CertificateException {
            if (chain == null || chain.length == 0) throw new CertificateException("sem certificado");
            seen = sha256(chain[0].getEncoded());
            if (pinned != null && !pinned.equalsIgnoreCase(seen)) {
                throw new CertificateException("Certificado do PC mudou. Pareie de novo.");
            }
        }

        @Override public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
    }

    static String sha256(byte[] data) throws CertificateException {
        try {
            byte[] d = MessageDigest.getInstance("SHA-256").digest(data);
            StringBuilder sb = new StringBuilder();
            for (byte b : d) sb.append(String.format("%02x", b));
            return sb.toString();
        } catch (Exception e) {
            throw new CertificateException(e);
        }
    }

    static String normalizeCode(String code) {
        StringBuilder sb = new StringBuilder();
        for (char c : code.toUpperCase(Locale.ROOT).toCharArray()) {
            if (c == 'I' || c == 'L') c = '1';
            if (c == 'O') c = '0';
            if (ALPHABET.indexOf(c) >= 0) sb.append(c);
        }
        return sb.toString();
    }

    static String proof(String code, String fingerprint) throws Exception {
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(normalizeCode(code).getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
        byte[] out = mac.doFinal(("slt-pair-v1|" + fingerprint.toLowerCase(Locale.ROOT)).getBytes(StandardCharsets.UTF_8));
        StringBuilder sb = new StringBuilder();
        for (byte b : out) sb.append(String.format("%02x", b));
        return sb.toString();
    }

    /** Somente IPs literais de redes privadas: nada de nomes, internet ou túneis. */
    static void requirePrivateHost(String host) throws IOException {
        if (!host.matches("^[0-9.]{7,15}$")) throw new IOException("Use o endereço IPv4 local mostrado no PC.");
        InetAddress addr = InetAddress.getByName(host);
        if (!(addr.isSiteLocalAddress() || addr.isLoopbackAddress() || addr.isLinkLocalAddress())) {
            throw new IOException("Somente endereços da rede local são aceitos.");
        }
    }

    private static HttpsURLConnection open(String host, int port, String path, PinTrust trust) throws Exception {
        requirePrivateHost(host);
        SSLContext ctx = SSLContext.getInstance("TLS");
        ctx.init(null, new TrustManager[]{trust}, null);
        HttpsURLConnection c = (HttpsURLConnection) new URL("https", host, port, path).openConnection();
        c.setSSLSocketFactory(ctx.getSocketFactory());
        // O IP não consta no certificado autoassinado; a confiança vem da impressão fixada.
        c.setHostnameVerifier((h, s) -> true);
        c.setConnectTimeout(8000);
        c.setReadTimeout(60000);
        c.setInstanceFollowRedirects(false);
        c.setUseCaches(false);
        return c;
    }

    private static Result read(HttpURLConnection c) throws IOException {
        int status = c.getResponseCode();
        InputStream in = status >= 400 ? c.getErrorStream() : c.getInputStream();
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        if (in != null) {
            byte[] buf = new byte[64 * 1024];
            int n;
            while ((n = in.read(buf)) > 0) {
                out.write(buf, 0, n);
                if (out.size() > MAX_BODY) throw new IOException("Resposta grande demais.");
            }
            in.close();
        }
        return new Result(status, out.toByteArray(), c.getContentType());
    }

    /** Pareamento: a prova usa a impressão do certificado desta mesma conexão. */
    static Result pair(String host, int port, String code, String deviceName, String[] fingerprintOut) throws Exception {
        PinTrust trust = new PinTrust(null);
        HttpsURLConnection c = open(host, port, "/m/pair", trust);
        try {
            c.setRequestMethod("POST");
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "application/json");
            c.connect();
            Certificate[] chain = c.getServerCertificates();
            String fp = sha256(chain[0].getEncoded());
            if (!fp.equals(trust.seen)) throw new IOException("Conexão inconsistente.");
            fingerprintOut[0] = fp;
            String body = "{\"proof\":\"" + proof(code, fp) + "\",\"device_name\":" + Json.quote(deviceName) + "}";
            try (OutputStream os = c.getOutputStream()) {
                os.write(body.getBytes(StandardCharsets.UTF_8));
            }
            return read(c);
        } finally {
            c.disconnect();
        }
    }

    static Result request(SecureStore store, String method, String path, String json) throws Exception {
        HttpsURLConnection c = open(store.host(), store.port(), path, new PinTrust(store.fingerprint()));
        try {
            c.setRequestMethod(method);
            c.setRequestProperty("Authorization", "Bearer " + store.token());
            c.setRequestProperty("Accept", "application/json");
            if (json != null && !"GET".equals(method)) {
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                byte[] data = json.getBytes(StandardCharsets.UTF_8);
                c.setFixedLengthStreamingMode(data.length);
                try (OutputStream os = c.getOutputStream()) {
                    os.write(data);
                }
            }
            return read(c);
        } finally {
            c.disconnect();
        }
    }
}
