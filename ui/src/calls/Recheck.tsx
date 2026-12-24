// #1073: a recheck nobody did, and an answer that was not recorded. Both call views say it before the options.
import type { JSX } from "react";
import type { Call } from "../api/types";

export function Recheck({ call }: { call: Call }): JSX.Element {
  return (
    <>
      {call.notRechecked?.map((asker) => (
        <p key={asker} className="recheck">
          Not rechecked: {asker} is parked.
        </p>
      ))}
      {call.refusedAnswer && <p className="recheck">Your answer "{call.refusedAnswer.answer}" was not recorded: the call was out of date.</p>}
    </>
  );
}
