package api

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/go-chi/chi/v5"
	"md/internal/storage"
)

const (
	testWorkspaceA = "11111111-1111-4111-8111-111111111111"
	testWorkspaceB = "22222222-2222-4222-8222-222222222222"
)

type memoryRenderCache struct {
	values map[string]string
	gets   int
}

func (c *memoryRenderCache) Get(_ context.Context, key string) (string, error) {
	c.gets++
	return c.values[key], nil
}

func (c *memoryRenderCache) Set(_ context.Context, key, value string) error {
	c.values[key] = value
	return nil
}

func (c *memoryRenderCache) Delete(_ context.Context, key string) error {
	delete(c.values, key)
	return nil
}

func requestForWorkspace(method, path, workspaceID string) *http.Request {
	r := httptest.NewRequest(method, path, nil)
	rctx := chi.NewRouteContext()
	parts := strings.Split(path, "/")
	rctx.URLParams.Add("id", parts[3])
	r = r.WithContext(context.WithValue(context.WithValue(r.Context(), chi.RouteCtxKey, rctx), workspaceCtxKey, workspaceID))
	return r
}

func duplicateFileAcrossWorkspaces(t *testing.T, basePath, contentA, contentB string) storage.File {
	t.Helper()
	rootA := filepath.Join(basePath, "workspaces", testWorkspaceA)
	rootB := filepath.Join(basePath, "workspaces", testWorkspaceB)
	f, err := storage.New(rootA).Create("workspace A", "", contentA)
	if err != nil {
		t.Fatalf("create file in workspace A: %v", err)
	}
	if err := os.MkdirAll(filepath.Join(rootB, "files"), 0750); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(rootB, ".meta"), 0750); err != nil {
		t.Fatal(err)
	}
	meta := f
	meta.Name = "workspace B"
	meta.Size = int64(len(contentB))
	if err := os.WriteFile(filepath.Join(rootB, "files", f.ID+".md"), []byte(contentB), 0600); err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(meta)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(rootB, ".meta", f.ID+".json"), encoded, 0600); err != nil {
		t.Fatal(err)
	}
	return f
}

func TestRenderCacheDoesNotCrossWorkspaces(t *testing.T) {
	basePath := t.TempDir()
	f := duplicateFileAcrossWorkspaces(t, basePath, "# Private A", "# Private B")
	cache := &memoryRenderCache{values: make(map[string]string)}
	h := newFilesHandler(basePath, cache)

	request := func(workspaceID string) *httptest.ResponseRecorder {
		r := requestForWorkspace(http.MethodGet, "/api/files/"+f.ID+"/render", workspaceID)
		res := httptest.NewRecorder()
		h.render(res, r)
		return res
	}

	if res := request(testWorkspaceA); res.Code != http.StatusOK || res.Header().Get("X-Cache") != "MISS" {
		t.Fatalf("workspace A initial render: status=%d cache=%q body=%s", res.Code, res.Header().Get("X-Cache"), res.Body.String())
	}
	resB := request(testWorkspaceB)
	if resB.Code != http.StatusOK || resB.Header().Get("X-Cache") != "MISS" || !strings.Contains(resB.Body.String(), "Private B") {
		t.Fatalf("workspace B received cross-workspace cache data: status=%d cache=%q body=%s", resB.Code, resB.Header().Get("X-Cache"), resB.Body.String())
	}
}

func TestWorkspaceScopedHandlersRejectForeignFilesBeforeAccess(t *testing.T) {
	basePath := t.TempDir()
	f, err := storage.New(filepath.Join(basePath, "workspaces", testWorkspaceA)).Create("workspace A", "", "# Private A")
	if err != nil {
		t.Fatal(err)
	}
	cache := &memoryRenderCache{values: map[string]string{renderCacheKey(testWorkspaceA, f.ID): `{"html":"private A"}`}}
	files := newFilesHandler(basePath, cache)
	fileRes := httptest.NewRecorder()
	files.render(fileRes, requestForWorkspace(http.MethodGet, "/api/files/"+f.ID+"/render", testWorkspaceB))
	if fileRes.Code != http.StatusNotFound || cache.gets != 0 {
		t.Fatalf("foreign render was not rejected before cache access: status=%d cache reads=%d body=%s", fileRes.Code, cache.gets, fileRes.Body.String())
	}

	collab := newCollabHandler(NewCollabHub(), basePath)
	eventsRes := httptest.NewRecorder()
	collab.events(eventsRes, requestForWorkspace(http.MethodGet, "/api/files/"+f.ID+"/events", testWorkspaceB))
	if eventsRes.Code != http.StatusNotFound {
		t.Fatalf("foreign events stream status=%d body=%s", eventsRes.Code, eventsRes.Body.String())
	}
	broadcastReq := requestForWorkspace(http.MethodPost, "/api/files/"+f.ID+"/broadcast", testWorkspaceB)
	broadcastReq.Body = io.NopCloser(strings.NewReader(`{"type":"edit"}`))
	broadcastRes := httptest.NewRecorder()
	collab.broadcast(broadcastRes, broadcastReq)
	if broadcastRes.Code != http.StatusNotFound {
		t.Fatalf("foreign broadcast status=%d body=%s", broadcastRes.Code, broadcastRes.Body.String())
	}
}

func TestCollaborationRoomsDoNotCrossWorkspaces(t *testing.T) {
	basePath := t.TempDir()
	f := duplicateFileAcrossWorkspaces(t, basePath, "# Private A", "# Private B")
	hub := NewCollabHub()
	h := newCollabHandler(hub, basePath)

	router := chi.NewRouter()
	router.Use(func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			workspaceID := r.Header.Get("X-Test-Workspace")
			r = r.WithContext(context.WithValue(r.Context(), workspaceCtxKey, workspaceID))
			next.ServeHTTP(w, r)
		})
	})
	router.Get("/api/files/{id}/events", h.events)
	router.Post("/api/files/{id}/broadcast", h.broadcast)
	server := httptest.NewServer(router)
	defer server.Close()

	streamCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	streamReq, err := http.NewRequestWithContext(streamCtx, http.MethodGet, server.URL+"/api/files/"+f.ID+"/events", nil)
	if err != nil {
		t.Fatal(err)
	}
	streamReq.Header.Set("X-Test-Workspace", testWorkspaceA)
	streamRes, err := http.DefaultClient.Do(streamReq)
	if err != nil {
		t.Fatalf("open SSE stream: %v", err)
	}
	reader := bufio.NewReader(streamRes.Body)
	if event := readSSEEvent(t, reader); !strings.Contains(event, "event: connected") {
		t.Fatalf("initial SSE event = %q, want connected", event)
	}

	postBroadcast := func(workspaceID, content string) string {
		t.Helper()
		body := strings.NewReader(`{"type":"edit","content":"` + content + `"}`)
		req, err := http.NewRequest(http.MethodPost, server.URL+"/api/files/"+f.ID+"/broadcast", body)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Test-Workspace", workspaceID)
		res, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("POST broadcast for %s: %v", workspaceID, err)
		}
		defer res.Body.Close()
		response, err := io.ReadAll(res.Body)
		if err != nil {
			t.Fatal(err)
		}
		if res.StatusCode != http.StatusOK {
			t.Fatalf("broadcast status=%d body=%s", res.StatusCode, response)
		}
		return string(response)
	}

	if got := postBroadcast(testWorkspaceA, "workspace A only"); !strings.Contains(got, `"delivered":1`) {
		t.Fatalf("workspace A broadcast was not delivered to its SSE client: %s", got)
	}
	for {
		event := readSSEEvent(t, reader)
		if strings.Contains(event, `"content":"workspace A only"`) {
			break
		}
	}
	if got := postBroadcast(testWorkspaceB, "workspace B only"); !strings.Contains(got, `"delivered":0`) {
		t.Fatalf("workspace B broadcast crossed into A: %s", got)
	}

	// Cancel the HTTP request and close the stream before the test server waits
	// for active handlers, so handler cleanup is complete before test teardown.
	cancel()
	_ = streamRes.Body.Close()
	server.Close()
}

func readSSEEvent(t *testing.T, reader *bufio.Reader) string {
	t.Helper()
	var lines []string
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("read SSE event: %v", err)
		}
		if strings.TrimSpace(line) == "" {
			return strings.Join(lines, "\n")
		}
		lines = append(lines, strings.TrimRight(line, "\r\n"))
	}
}
