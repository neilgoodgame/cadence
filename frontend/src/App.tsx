import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { AuthProvider } from "./auth/AuthContext";
import { RequireAuth } from "./auth/RequireAuth";
import { AppShell } from "./layout/AppShell";
import { ActivitiesScreen } from "./screens/ActivitiesScreen";
import { ActivityAnalysisScreen } from "./screens/ActivityAnalysisScreen";
import { StreamEditorScreen } from "./screens/activity-analysis/editor/StreamEditorScreen";
import { AdminScreen } from "./screens/AdminScreen";
import { BestEffortsScreen } from "./screens/BestEffortsScreen";
import { CalendarScreen } from "./screens/CalendarScreen";
import { DashboardScreen } from "./screens/DashboardScreen";
import { DeviceAgreementTrendScreen } from "./screens/DeviceAgreementTrendScreen";
import { GearScreen } from "./screens/GearScreen";
import { ImportScreen } from "./screens/ImportScreen";
import { LoginScreen } from "./screens/LoginScreen";
import { PreferencesScreen } from "./screens/PreferencesScreen";
import { PublicRaceScreen } from "./screens/PublicRaceScreen";
import { RaceDetailScreen } from "./screens/RaceDetailScreen";
import { RacesScreen } from "./screens/RacesScreen";
import { ScheduledWorkoutScreen } from "./screens/ScheduledWorkoutScreen";
import { ThresholdHistoryScreen } from "./screens/ThresholdHistoryScreen";
import { VerifyEmailScreen } from "./screens/VerifyEmailScreen";
import { WorkoutDesignerScreen } from "./screens/WorkoutDesignerScreen";
import { WorkoutComparisonScreen } from "./screens/workouts/WorkoutComparisonScreen";
import { WorkoutDetailScreen } from "./screens/workouts/WorkoutDetailScreen";

const queryClient = new QueryClient();

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <AuthProvider>
          <Routes>
            <Route path="/login" element={<LoginScreen />} />
            <Route path="/verify-email" element={<VerifyEmailScreen />} />
            <Route path="/public/races/:id" element={<PublicRaceScreen />} />
            <Route element={<RequireAuth />}>
              <Route element={<AppShell />}>
                <Route path="/" element={<DashboardScreen />} />
                <Route path="/activities" element={<ActivitiesScreen />} />
                <Route path="/activities/:id" element={<ActivityAnalysisScreen />} />
                {/* Issue #671's stream editor. StreamEditorScreen guards an unknown :field itself
                    (it refuses rather than redirecting, since no other field is editable) - same
                    guard placement as the two :field routes below. */}
                <Route path="/activities/:id/edit/:field" element={<StreamEditorScreen />} />
                <Route path="/admin" element={<AdminScreen />} />
                <Route path="/best-efforts" element={<BestEffortsScreen />} />
                <Route path="/calendar" element={<CalendarScreen />} />
                {/* DeviceAgreementTrendScreen itself redirects an invalid :field to power (via
                    Navigate) - same guard placement as /thresholds/:field above. */}
                <Route path="/devices/:field/agreement-trend" element={<DeviceAgreementTrendScreen />} />
                <Route path="/gear" element={<GearScreen />} />
                <Route path="/import" element={<ImportScreen />} />
                <Route path="/workouts" element={<WorkoutDesignerScreen />} />
                <Route path="/workouts/:id" element={<WorkoutDetailScreen />} />
                <Route path="/workouts/:id/compare" element={<WorkoutComparisonScreen />} />
                <Route path="/preferences" element={<PreferencesScreen />} />
                <Route path="/races" element={<RacesScreen />} />
                <Route path="/races/:raceId" element={<RaceDetailScreen />} />
                <Route path="/scheduled/:id" element={<ScheduledWorkoutScreen />} />
                <Route path="/thresholds/:field" element={<ThresholdHistoryScreen />} />
                {/* ThresholdHistoryScreen itself redirects an invalid :field to /thresholds/ftp
                    (via Navigate) - it already needs the field param to build the Current zones
                    card and field tabs, so the guard lives there rather than duplicated here. */}
              </Route>
            </Route>
          </Routes>
        </AuthProvider>
      </BrowserRouter>
    </QueryClientProvider>
  );
}
