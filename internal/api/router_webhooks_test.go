package api

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"md/internal/config"
)

// The webhook API was shared by every anonymous workspace, never wired to
// file events (Manager.Dispatch had no caller) and accepted unbounded
// payloads persisted to .webhooks.json and reloaded in RAM at boot. It must
// no longer be routed.
func TestRouterDoesNotExposeWebhookAPI(t *testing.T) {
	root := t.TempDir()
	webRoot := filepath.Join(root, "web")
	storageDir := filepath.Join(root, "storage")
	for _, dir := range []string{webRoot, storageDir} {
		if err := os.MkdirAll(dir, 0o750); err != nil {
			t.Fatalf("mkdir %s: %v", dir, err)
		}
	}
	if err := os.WriteFile(filepath.Join(webRoot, "index.html"), []byte("<html><body>spa</body></html>"), 0o640); err != nil {
		t.Fatalf("write index: %v", err)
	}

	cfg := &config.Config{
		WebRoot:        webRoot,
		StoragePath:    storageDir,
		AppURL:         "http://localhost",
		CORSRoots:      []string{"http://localhost"},
		AllowAnonymous: true,
	}
	router := NewRouter(cfg, nil, "test")

	req := httptest.NewRequest(http.MethodGet, "/api/webhooks", nil)
	res := httptest.NewRecorder()
	router.ServeHTTP(res, req)

	if strings.Contains(res.Body.String(), `"webhooks"`) {
		t.Fatalf("GET /api/webhooks still serves the shared webhook list: %d %s", res.Code, res.Body.String())
	}
	if _, err := os.Stat(filepath.Join(storageDir, ".webhooks.json")); err == nil {
		t.Fatal(".webhooks.json must not be created")
	}
}
