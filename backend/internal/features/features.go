package features

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"slices"
	"strings"
	"time"

	"github.com/AndyHolt/will-it-rain/backend/internal/forecast"
)

// The two seasonal features build_features appends after the lags. They are
// derived (from the anchor timestamp) rather than read. So they are a special
// case that must be handled in code.
const (
	hourOfDayFeature = "hour_of_day"
	monthFeature     = "month"
)

// Spec is the feature-assembly half of serving.json: the columns the model
// expects, in the order it expects them, and what it was fitted without.
type Spec struct {
	// FeatureCols is the model's input order. Vector returns one value per
	// entry, in this order.
	FeatureCols []string `json:"feature_cols"`

	// LagHours are the offsets build_features made lagged copies at, and so
	// the only "__lagNh" suffixes that mean anything here.
	LagHours []int `json:"lag_hours"`

	// SparseColumns were dropped before fitting because their presence varied
	// over the training window, so the model never saw them.
	SparseColumns []string `json:"sparse_columns"`

	// SchemaVersion 1 uses anchor + lag features; 2 adds exact-hour leads.
	// Old serving.json files omit it, so ParseSpec defaults to 1.
	SchemaVersion int `json:"-"`
}

// ParseSpec reads the feature-assembly fields out of serving.json.
//
// Unknown fields are ignored deliberately: threshold, prediction_window_hours
// and the isotonic knots share the file and belong to scoring, not to feature
// assembly. Each package declaring only the fields it consumes keeps that
// split visible in the types rather than in a comment.
func ParseSpec(servingJSON []byte) (*Spec, error) {
	var spec Spec
	if err := json.Unmarshal(servingJSON, &spec); err != nil {
		return nil, fmt.Errorf("parsing serving.json: %w", err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(servingJSON, &fields); err != nil {
		return nil, fmt.Errorf("parsing serving.json: %w", err)
	}
	spec.SchemaVersion = 1
	if raw, ok := fields["schema_version"]; ok {
		if string(raw) == "null" || json.Unmarshal(raw, &spec.SchemaVersion) != nil {
			return nil, errors.New("serving.json has invalid schema_version")
		}
	}
	if spec.SchemaVersion != 1 && spec.SchemaVersion != 2 {
		return nil, fmt.Errorf("unsupported serving.json schema_version %d", spec.SchemaVersion)
	}
	if err := spec.validate(); err != nil {
		return nil, err
	}
	return &spec, nil
}

// validate reconstructs the only ordered column list this schema can build.
// A wrong suffix or permutation is a broken artefact, not a missing weather
// value. The base columns are the unsuffixed prefix of the saved feature list.
func (s *Spec) validate() error {
	if len(s.FeatureCols) == 0 {
		return errors.New("serving.json names no feature_cols")
	}
	seenLags := make(map[int]bool)
	for _, lag := range s.LagHours {
		if lag <= 0 || seenLags[lag] {
			return fmt.Errorf("serving.json lag_hours contains %d, which is not a distinct positive lag", lag)
		}
		seenLags[lag] = true
	}
	seenSparse := make(map[string]bool)
	for _, column := range s.SparseColumns {
		model, variable, ok := strings.Cut(column, "__")
		if !ok || model == "" || variable == "" || strings.Contains(variable, "__") || seenSparse[column] || (s.SchemaVersion == 2 && !supportedVariable(variable)) {
			return fmt.Errorf("serving.json has invalid or duplicate sparse column %q", column)
		}
		seenSparse[column] = true
	}

	var base []string
	seenBase := make(map[string]bool)
	for _, name := range s.FeatureCols {
		model, variable, ok := strings.Cut(name, "__")
		if !ok || model == "" || variable == "" || strings.Contains(variable, "__") || seenSparse[name] || seenBase[name] {
			break
		}
		if s.SchemaVersion == 2 && !supportedVariable(variable) {
			break
		}
		base = append(base, name)
		seenBase[name] = true
	}
	if len(base) == 0 {
		return errors.New("serving.json feature_cols have no forecast base columns")
	}
	want := slices.Clone(base)
	for _, lag := range s.LagHours {
		for _, column := range base {
			want = append(want, fmt.Sprintf("%s__lag%dh", column, lag))
		}
	}
	if s.SchemaVersion == 2 {
		for lead := 1; lead <= 3; lead++ {
			for _, column := range base {
				want = append(want, fmt.Sprintf("%s__lead%dh", column, lead))
			}
		}
		for _, column := range base {
			_, variable, _ := strings.Cut(column, "__")
			if isTotal(variable) {
				want = append(want, column+"__lead4h")
			}
		}
	}
	want = append(want, hourOfDayFeature, monthFeature)
	if !slices.Equal(s.FeatureCols, want) {
		return errors.New("serving.json feature_cols do not match the ordered schema features")
	}
	return nil
}

func isTotal(variable string) bool {
	return variable == "precipitation" || variable == "rain" || variable == "showers"
}

func supportedVariable(variable string) bool {
	switch variable {
	case "temperature_2m", "relative_humidity_2m", "apparent_temperature",
		"cloud_cover", "wind_speed_10m", "wind_direction_10m":
		return true
	default:
		return isTotal(variable)
	}
}

// Vector assembles the model's input row at anchor, in FeatureCols order.
//
// Missing values come back as NaN rather than as an error: LightGBM sends NaN
// down each split's learned default direction, so a feature the forecast does
// not carry is one the model was fitted to cope with.
func (s *Spec) Vector(f *forecast.Forecast, anchor time.Time) ([]float64, error) {
	anchor = anchor.UTC()
	rows, err := s.rowsByOffset(f, anchor)
	if err != nil {
		return nil, err
	}

	vector := make([]float64, len(s.FeatureCols))
	for i, name := range s.FeatureCols {
		vector[i], _ = s.lookup(f, rows, anchor, name)
	}
	return vector, nil
}

// rowsByOffset finds the anchor (0), past lags (negative offsets) and, for
// v2, future leads (positive offsets) at exact timestamps. A missing hour
// stays absent, never borrowing a value from an adjacent row. The existing
// v1 Go lag lookup was already timestamp-based and is retained unchanged.
func (s *Spec) rowsByOffset(f *forecast.Forecast, anchor time.Time) (map[int]int, error) {
	row, ok := rowAt(f, anchor)
	if !ok {
		return nil, fmt.Errorf(
			"forecast covers %s and does not include the anchor hour %s",
			describeRange(f), anchor.Format(time.RFC3339),
		)
	}

	rows := make(map[int]int, len(s.LagHours)+5)
	rows[0] = row
	for _, lag := range s.LagHours {
		if row, ok := rowAt(f, anchor.Add(-time.Duration(lag)*time.Hour)); ok {
			rows[-lag] = row
		}
	}
	if s.SchemaVersion == 2 {
		for lead := 1; lead <= 4; lead++ {
			if row, ok := rowAt(f, anchor.Add(time.Duration(lead)*time.Hour)); ok {
				rows[lead] = row
			}
		}
	}
	return rows, nil
}

// gap says why a feature could not be filled. Vector treats every gap the
// same — NaN, which is what the model was fitted to cope with — so this is
// only read by Missing, which has to tell Open-Meteo's routine sparseness
// apart from a forecast that no longer answers what the model asks for.
type gap uint8

const (
	// filled: a real value, and the only case carrying one.
	filled gap = iota

	// unfitted: dropped before fitting, so missing by definition rather than
	// by anything the forecast did or did not send.
	unfitted

	// absentColumn: the forecast carries no such column, at any hour.
	absentColumn

	// uncoveredHour: the column is there, but has no row at the hour this
	// feature reads — a lag reaching past the start of the forecast, or a
	// column that ends before Times does.
	uncoveredHour

	// noValue: column and hour are both there, and hold NaN.
	noValue
)

// lookup resolves one feature name, following the same four cases
// build_features produces, and says which of them it took.
func (s *Spec) lookup(f *forecast.Forecast, rows map[int]int, anchor time.Time, name string) (float64, gap) {
	switch name {
	case hourOfDayFeature:
		return float64(anchor.Hour()), filled
	case monthFeature:
		return float64(anchor.Month()), filled
	}

	column, offset := s.splitFeature(name)
	// Dropped before the model ever saw them, so they are missing by
	// definition — the column arriving in the forecast anyway does not make it
	// a feature. build_features is handed the trimmed frame for the same
	// reason.
	if slices.Contains(s.SparseColumns, column) {
		return math.NaN(), unfitted
	}
	values, ok := f.Columns[column]
	if !ok {
		return math.NaN(), absentColumn
	}
	row, ok := rows[offset]
	// The bounds check restates Forecast's every-column-is-len(Times) rule
	// rather than trusting it: a feature that reads NaN is recoverable, and a
	// panic during startup is not.
	if !ok || row >= len(values) {
		return math.NaN(), uncoveredHour
	}
	if value := values[row]; !math.IsNaN(value) {
		return value, filled
	}
	return math.NaN(), noValue
}

// splitFeature resolves names validated by ParseSpec. A negative offset is a
// lag, a positive offset a lead; zero reads the anchor. Manually constructed
// v1 specs keep the old unknown-suffix fallback to an absent base column.
func (s *Spec) splitFeature(name string) (string, int) {
	for _, lag := range s.LagHours {
		if column, ok := strings.CutSuffix(name, fmt.Sprintf("__lag%dh", lag)); ok {
			return column, -lag
		}
	}
	if s.SchemaVersion == 2 {
		for lead := 1; lead <= 4; lead++ {
			if column, ok := strings.CutSuffix(name, fmt.Sprintf("__lead%dh", lead)); ok {
				return column, lead
			}
		}
	}
	return name, 0
}

// rowAt finds the row for an hour. Forecast.Times is ascending, so a miss
// hands back the insertion point, which PickAnchor uses to step backwards.
func rowAt(f *forecast.Forecast, at time.Time) (int, bool) {
	return slices.BinarySearchFunc(f.Times, at, func(t, target time.Time) int {
		return t.Compare(target)
	})
}

// describeRange renders the hours a forecast covers, for error messages that
// say how far off an anchor was rather than only that it missed.
func describeRange(f *forecast.Forecast) string {
	if len(f.Times) == 0 {
		return "no hours"
	}
	return fmt.Sprintf(
		"%s → %s",
		f.Times[0].Format(time.RFC3339), f.Times[len(f.Times)-1].Format(time.RFC3339),
	)
}
