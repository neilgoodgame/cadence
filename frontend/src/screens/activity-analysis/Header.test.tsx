// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router-dom";
import { deleteActivity, listTags } from "../../api/activities";
import { listRaces } from "../../api/races";
import { ApiError, type Activity } from "../../api/types";
import { renderWithProviders } from "../../test/renderWithProviders";
import { Header } from "./Header";

vi.mock("../../api/activities");
vi.mock("../../api/races");

afterEach(() => vi.restoreAllMocks());

it("shows a refused deletion and lets the athlete retry without leaving the activity", async () => {
  const user = userEvent.setup();
  const activity = {
    id: "act_770", sport: "swim", name: "Morning swim", start_date: "2026-06-13T08:00:00Z", tags: [],
  } as unknown as Activity;
  vi.mocked(listTags).mockResolvedValue({ data: [] });
  vi.mocked(listRaces).mockResolvedValue({ data: [] });
  vi.spyOn(window, "confirm").mockReturnValue(true);
  const message = "A threshold and TSS rebuild is running for this athlete. Try again once it finishes.";
  vi.mocked(deleteActivity)
    .mockRejectedValueOnce(new ApiError(409, { error: { type: "conflict", code: "conflict", message, param: null } }))
    .mockResolvedValueOnce(undefined);

  renderWithProviders(
    <Routes>
      <Route path="/" element={<Header activity={activity} />} />
      <Route path="/activities" element={<div>Activity list</div>} />
    </Routes>,
  );
  await user.click(screen.getByTitle("Delete activity"));
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  expect(screen.getByTitle("Delete activity")).toBeEnabled();
  await user.click(screen.getByTitle("Delete activity"));
  expect(await screen.findByText("Activity list")).toBeVisible();
  expect(deleteActivity).toHaveBeenCalledTimes(2);
  expect(deleteActivity).toHaveBeenLastCalledWith(activity.id);
});
