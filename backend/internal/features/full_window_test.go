package features

import (
	"encoding/json"
	"math"
	"slices"
	"testing"
	"time"
)

type fullWindowFixture struct {
	Forecast      goldenForecast `json:"forecast"`
	AnchorUTC     string         `json:"anchor_utc"`
	FeatureCols   []string       `json:"feature_cols"`
	FeatureVector []*float64     `json:"feature_vector"`
}

func readFullWindow(t *testing.T) (fullWindowFixture, *Spec) {
	t.Helper()
	body := readTestdata(t, "full_window_synthetic.json")
	var fixture fullWindowFixture
	if err := json.Unmarshal(body, &fixture); err != nil {
		t.Fatal(err)
	}
	spec, err := ParseSpec(body)
	if err != nil {
		t.Fatalf("ParseSpec(full_window_synthetic.json): %v", err)
	}
	return fixture, spec
}

func TestFullWindowMatchesPythonSyntheticVector(t *testing.T) {
	fixture, spec := readFullWindow(t)
	if spec.SchemaVersion != 2 || !slices.Equal(spec.FeatureCols, fixture.FeatureCols) {
		t.Fatal("synthetic fixture and v2 serving spec disagree")
	}
	frame := fixture.Forecast.build(t)
	anchor := parseTime(t, fixture.AnchorUTC)
	gotAnchor, err := PickAnchor(frame, anchor.Add(30*time.Minute))
	if err != nil || gotAnchor != anchor {
		t.Fatalf("PickAnchor = %v, %v, want %v", gotAnchor, err, anchor)
	}
	vector, err := spec.Vector(frame, anchor)
	if err != nil {
		t.Fatal(err)
	}
	assertVector(t, spec.FeatureCols, vector, fixture.FeatureVector)
	missing, err := spec.Missing(frame, anchor)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(missing.Leads, []int{1}) || len(missing.Lags) != 0 || missing.Values != 2 || len(missing.Columns) != 0 {
		t.Fatalf("Missing = %+v, want lead 1, two NaN values and no absent columns/lags", missing)
	}
	if got := spec.AbsentColumns(frame); len(got) != 0 {
		t.Fatalf("AbsentColumns = %v, want none", got)
	}

	// A column absent from the entire response is not an uncovered lead or a
	// NaN value; all its features read NaN and Missing names it once.
	delete(frame.Columns, "ukmo__rain")
	missing, err = spec.Missing(frame, anchor)
	if err != nil || !slices.Equal(missing.Columns, []string{"ukmo__rain"}) || missing.Values != 0 || !slices.Equal(missing.Leads, []int{1}) {
		t.Fatalf("after removing rain: Missing = %+v, %v", missing, err)
	}
	if got := spec.AbsentColumns(frame); !slices.Equal(got, missing.Columns) {
		t.Fatalf("AbsentColumns = %v, Missing.Columns = %v", got, missing.Columns)
	}
}

func TestFullWindowUncoveredLastTotalAndNoAnchorShift(t *testing.T) {
	fixture, spec := readFullWindow(t)
	frame := fixture.Forecast.build(t)
	frame.Times = frame.Times[:len(frame.Times)-1]
	for col, values := range frame.Columns {
		frame.Columns[col] = values[:len(values)-1]
	}
	anchor := parseTime(t, fixture.AnchorUTC)
	vector, err := spec.Vector(frame, anchor)
	if err != nil {
		t.Fatal(err)
	}
	if !math.IsNaN(vector[21]) || !math.IsNaN(vector[22]) {
		t.Fatalf("end-stamped total at T+4 should be NaN: %v", vector[21:23])
	}
	missing, err := spec.Missing(frame, anchor)
	if err != nil || !slices.Equal(missing.Leads, []int{1, 4}) {
		t.Fatalf("Missing = %+v, %v, want uncovered leads 1 and 4", missing, err)
	}
	got, err := PickAnchor(frame, anchor.Add(90*time.Minute))
	if err != nil || got != anchor {
		t.Fatalf("PickAnchor moved to a future hour: %v, %v", got, err)
	}
}

func TestParseSpecRejectsBadSchemaAndFeatureLists(t *testing.T) {
	fixture := readTestdata(t, "full_window_synthetic.json")
	var data map[string]any
	if err := json.Unmarshal(fixture, &data); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, field string
		value       any
	}{
		{"unsupported version", "schema_version", 3},
		{"null version", "schema_version", nil},
		{"string version", "schema_version", "2"},
		{"duplicate lags", "lag_hours", []int{1, 1}},
		{"zero lag", "lag_hours", []int{0}},
		{"unknown sparse", "sparse_columns", []string{"ukmo__rain"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			data[tc.field] = tc.value
			body, _ := json.Marshal(data)
			if _, err := ParseSpec(body); err == nil {
				t.Fatalf("ParseSpec accepted %s=%v", tc.field, tc.value)
			}
			if err := json.Unmarshal(fixture, &data); err != nil {
				t.Fatal(err)
			}
		})
	}
	for _, tc := range []struct{ name, replacement string }{
		{"wrong lead4 instant", "ukmo__temperature_2m__lead4h"},
		{"wrong lead hour", "ukmo__precipitation__lead5h"},
		{"wrong order", "ukmo__rain__lead2h"},
		{"unknown variable", "ukmo__other__lead4h"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var spec map[string]any
			if err := json.Unmarshal(fixture, &spec); err != nil {
				t.Fatal(err)
			}
			cols := spec["feature_cols"].([]any)
			cols[21] = tc.replacement
			body, _ := json.Marshal(spec)
			if _, err := ParseSpec(body); err == nil {
				t.Fatalf("ParseSpec accepted %s", tc.name)
			}
		})
	}
}
