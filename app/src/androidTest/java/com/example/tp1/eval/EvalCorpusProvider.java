package com.example.tp1.eval;

import android.content.Intent;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.os.ParcelFileDescriptor;
import android.provider.DocumentsContract;
import android.provider.DocumentsContract.Document;
import android.provider.DocumentsContract.Root;
import android.provider.DocumentsProvider;
import java.io.File;
import java.io.FileNotFoundException;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Read-only eval corpus: exposes the test APK's files/ens/ (staged by eval/scripts with run-as) as one tree "ens".
 * Document ids are the file names without extension (unit_id: ENS01 for the ensayo, D0001 for P100); display names
 * keep the extension. "eval-corpus-files" lists names, sizes and SHA-256 without granting anything (T3 preflight).
 * Java keeps this standalone test-APK component independent of TP1's Kotlin runtime, like BrowserFixtureProvider.
 */
public class EvalCorpusProvider extends DocumentsProvider {
    static final String AUTHORITY = "com.example.tp1.eval.corpus";
    static final String TREE = "ens";
    private static final String[] DOCUMENT_COLUMNS = {Document.COLUMN_DOCUMENT_ID, Document.COLUMN_DISPLAY_NAME,
        Document.COLUMN_MIME_TYPE, Document.COLUMN_SIZE, Document.COLUMN_LAST_MODIFIED, Document.COLUMN_FLAGS};

    @Override public boolean onCreate() { return true; }

    private File directory() { return new File(getContext().getFilesDir(), "ens"); }

    private List<File> files() {
        File[] listed = directory().listFiles();
        List<File> result = new ArrayList<>();
        // ENSnn: ensayo corpus (T2); Dnnnn: P100 corpus (T3, INC-0015).
        if (listed != null) for (File file : listed) if (file.isFile() && file.getName().matches("(ENS[0-9]{2}|D[0-9]{4})\\.[a-z0-9]{1,8}")) result.add(file);
        result.sort((a, b) -> a.getName().compareTo(b.getName()));
        return result;
    }

    private File file(String id) throws FileNotFoundException {
        for (File file : files()) if (unit(file).equals(id)) return file;
        throw new FileNotFoundException(id);
    }

    private static String unit(File file) { return file.getName().substring(0, file.getName().lastIndexOf('.')); }

    static String mime(String name) {
        switch (name.substring(name.lastIndexOf('.') + 1).toLowerCase(Locale.ROOT)) {
            case "pdf": return "application/pdf";
            case "docx": return "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
            case "xlsx": return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
            case "txt": return "text/plain";
            case "jpg": case "jpeg": return "image/jpeg";
            case "png": return "image/png";
            case "webp": return "image/webp";
            default: return "application/octet-stream";
        }
    }

    private void addFile(MatrixCursor cursor, File file) {
        cursor.addRow(new Object[] {unit(file), file.getName(), mime(file.getName()), file.length(), file.lastModified(), 0});
    }

    @Override public Cursor queryRoots(String[] projection) {
        MatrixCursor cursor = new MatrixCursor(new String[] {Root.COLUMN_ROOT_ID, Root.COLUMN_DOCUMENT_ID, Root.COLUMN_TITLE, Root.COLUMN_FLAGS});
        cursor.addRow(new Object[] {"eval", TREE, "TP1 corpus de ensayo", Root.FLAG_LOCAL_ONLY | Root.FLAG_SUPPORTS_IS_CHILD});
        return cursor;
    }

    @Override public Cursor queryDocument(String id, String[] projection) throws FileNotFoundException {
        MatrixCursor cursor = new MatrixCursor(DOCUMENT_COLUMNS);
        if (id.equals(TREE)) cursor.addRow(new Object[] {TREE, "ensayo", Document.MIME_TYPE_DIR, null, directory().lastModified(), 0});
        else addFile(cursor, file(id));
        return cursor;
    }

    @Override public Cursor queryChildDocuments(String id, String[] projection, String sortOrder) throws FileNotFoundException {
        if (!id.equals(TREE)) throw new FileNotFoundException(id);
        MatrixCursor cursor = new MatrixCursor(DOCUMENT_COLUMNS);
        for (File file : files()) addFile(cursor, file);
        return cursor;
    }

    @Override public boolean isChildDocument(String parent, String child) {
        if (!parent.equals(TREE)) return false;
        for (File file : files()) if (unit(file).equals(child)) return true;
        return false;
    }

    @Override public ParcelFileDescriptor openDocument(String id, String mode, CancellationSignal signal) throws FileNotFoundException {
        if (!mode.equals("r")) throw new FileNotFoundException("Read-only corpus");
        return ParcelFileDescriptor.open(file(id), ParcelFileDescriptor.MODE_READ_ONLY);
    }

    @Override public Bundle call(String method, String arg, Bundle extras) {
        if (method.equals("eval-corpus-grant")) {
            Uri uri = DocumentsContract.buildTreeDocumentUri(AUTHORITY, TREE);
            getContext().grantUriPermission("com.example.tp1", uri,
                Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION | Intent.FLAG_GRANT_PREFIX_URI_PERMISSION);
            Bundle result = new Bundle();
            result.putString("uri", uri.toString());
            ArrayList<String> names = new ArrayList<>();
            for (File file : files()) names.add(file.getName());
            result.putStringArrayList("files", names);
            return result;
        }
        if (method.equals("eval-corpus-files")) {
            // Read-only listing for the preflight: no URI grant, nothing written.
            List<File> corpus = files();
            ArrayList<String> names = new ArrayList<>();
            ArrayList<String> hashes = new ArrayList<>();
            long[] sizes = new long[corpus.size()];
            int i = 0;
            File[] all = directory().listFiles();
            int ignored = 0;
            if (all != null) for (File f : all) if (!corpus.contains(f)) ignored++;
            for (File file : corpus) {
                names.add(file.getName());
                hashes.add(sha256(file));
                sizes[i++] = file.length();
            }
            Bundle result = new Bundle();
            result.putStringArrayList("files", names);
            result.putStringArrayList("sha256", hashes);
            result.putLongArray("sizes", sizes);
            result.putInt("ignored_entries", ignored);
            return result;
        }
        return super.call(method, arg, extras);
    }

    private static String sha256(File file) {
        try (java.io.InputStream in = new java.io.FileInputStream(file)) {
            java.security.MessageDigest digest = java.security.MessageDigest.getInstance("SHA-256");
            byte[] buffer = new byte[1 << 16];
            for (int n; (n = in.read(buffer)) > 0; ) digest.update(buffer, 0, n);
            StringBuilder hex = new StringBuilder();
            for (byte b : digest.digest()) hex.append(String.format(Locale.ROOT, "%02x", b));
            return hex.toString();
        } catch (java.io.IOException | java.security.NoSuchAlgorithmException error) {
            return "error: " + error.getMessage();
        }
    }
}
