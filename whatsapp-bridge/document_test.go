package main

import (
	"mime"
	"testing"

	"go.mau.fi/whatsmeow"
)

func TestDocumentMessageMetadata(t *testing.T) {
	tests := []struct {
		path     string
		fileName string
		mimeType string
	}{
		{`C:\a b\Quiet (x).pdf`, "Quiet (x).pdf", "application/pdf"},
		{"/tmp/r.xlsx", "r.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
		{"noext", "noext", "application/octet-stream"},
		{"x.PDF", "x.PDF", "application/pdf"},
		{`C:\tmp/work\report.DOCX`, "report.DOCX", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
		{"slides.pptx", "slides.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"},
		{"notes.txt", "notes.txt", "text/plain"},
		{"data.csv", "data.csv", "text/csv"},
		{"files.zip", "files.zip", "application/zip"},
		{"index.html", "index.html", mime.TypeByExtension(".html")},
		{"/tmp/archive.pdf/unknown.wa-unknown-type-test", "unknown.wa-unknown-type-test", "application/octet-stream"},
	}
	const caption = "Document caption"
	for _, tt := range tests {
		t.Run(tt.path, func(t *testing.T) {
			doc := newDocumentMessage(mediaFileName(tt.path), caption, whatsmeow.UploadResponse{})
			if got := doc.GetFileName(); got != tt.fileName {
				t.Errorf("FileName = %q, want %q", got, tt.fileName)
			}
			if got := doc.GetTitle(); got != tt.fileName {
				t.Errorf("Title = %q, want %q", got, tt.fileName)
			}
			if got := doc.GetMimetype(); got != tt.mimeType {
				t.Errorf("Mimetype = %q, want %q", got, tt.mimeType)
			}
			if got := doc.GetCaption(); got != caption {
				t.Errorf("Caption = %q, want %q", got, caption)
			}
		})
	}
}
