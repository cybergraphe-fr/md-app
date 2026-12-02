package api

import (
	"testing"

	"md/internal/cache"
)

func TestOptionalRenderCacheNormalizesNilClient(t *testing.T) {
	var client *cache.Client
	if got := optionalRenderCache(client); got != nil {
		t.Fatalf("optionalRenderCache(nil) = %#v, want nil interface", got)
	}
}
