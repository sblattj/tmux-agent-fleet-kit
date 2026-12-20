// What a second start of the app does while one copy already runs (#1013).
//
// The single-instance plugin ends the second copy and calls the first one, which gets the second one's arguments and
// folder but not its environment. Plain choices, no Tauri types, so the tests below also run alone:
// `rustc --edition 2021 --test src/second.rs -o /tmp/second && /tmp/second`.

/// How a start with FLEET_UI_BACKGROUND=1 tells the running copy so: the argument it starts itself again with.
pub const QUIET_ARG: &str = "--background";

/// What the window shows.
#[derive(Debug, Clone, PartialEq)]
pub enum Page {
    /// The hub is starting, or its page is being built.
    Opening,
    /// The hub's page, at this URL. Its token is new each time the hub starts.
    Open(String),
    /// The error page. Its text says to open Fleet UI again.
    Failed,
}

/// What the running copy does about its hub.
#[derive(Debug, Clone, PartialEq)]
pub enum Hub {
    Leave,
    /// Open it again: the window shows an error.
    Open,
    /// The window shows the hub that was at this URL: open it again only if that one is gone.
    Check(String),
}

#[derive(Debug, PartialEq)]
pub struct Answer {
    /// Bring the window back from minimized, show it and give it the focus.
    pub front: bool,
    pub hub: Hub,
}

/// Does this start count as a copy of the running app? One given a hub address (FLEET_UI_HUB_URL) does not: it shows
/// another fleet, so it runs beside the app.
pub fn one_copy(has_address: bool) -> bool {
    !has_address
}

/// Must this start run itself again with QUIET_ARG?
pub fn must_say_quiet(background: bool, args: &[String]) -> bool {
    background && !is_quiet(args)
}

pub fn is_quiet(args: &[String]) -> bool {
    args.iter().any(|a| a == QUIET_ARG)
}

impl Page {
    /// Another start reached the running copy. Work on the hub is claimed here (the page counts as Opening), so two
    /// starts in a row never do it twice.
    pub fn second_start(&mut self, args: &[String]) -> Answer {
        if is_quiet(args) {
            return Answer { front: false, hub: Hub::Leave };
        }
        let hub = match std::mem::replace(self, Page::Opening) {
            Page::Opening => Hub::Leave,
            Page::Open(url) => Hub::Check(url),
            Page::Failed => Hub::Open,
        };
        Answer { front: true, hub }
    }

    /// macOS starts no second copy for a click in the Dock or a plain `open`: it tells the running one. The window
    /// comes back either way; this says what to do about the hub. A copy with its own hub address has no other hub.
    pub fn reopened(&mut self, has_address: bool) -> Hub {
        if has_address && matches!(self, Page::Open(_)) {
            return Hub::Leave;
        }
        self.second_start(&[]).hub
    }
}

#[cfg(test)]
mod tests {
    use super::{must_say_quiet, one_copy, Answer, Hub, Page};

    const URL: &str = "http://127.0.0.1:7343/app/?t=one";

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|a| a.to_string()).collect()
    }

    #[test]
    fn a_second_start_brings_the_window_back() {
        let mut page = Page::Open(URL.into());
        assert_eq!(page.second_start(&args(&["fleet-ui"])), Answer { front: true, hub: Hub::Check(URL.into()) });
    }

    #[test]
    fn a_copy_that_is_still_starting_only_comes_to_the_front() {
        let mut page = Page::Opening;
        assert_eq!(page.second_start(&args(&["fleet-ui"])), Answer { front: true, hub: Hub::Leave });
        assert_eq!(page, Page::Opening);
    }

    #[test]
    fn a_failed_start_is_tried_again_once() {
        let mut page = Page::Failed;
        assert_eq!(page.second_start(&args(&["fleet-ui"])), Answer { front: true, hub: Hub::Open });
        assert_eq!(page.second_start(&args(&["fleet-ui"])), Answer { front: true, hub: Hub::Leave });
    }

    #[test]
    fn two_starts_in_a_row_check_the_hub_once() {
        let mut page = Page::Open(URL.into());
        page.second_start(&[]);
        assert_eq!(page.second_start(&[]), Answer { front: true, hub: Hub::Leave });
    }

    #[test]
    fn a_background_start_changes_nothing() {
        for was in [Page::Opening, Page::Open(URL.into()), Page::Failed] {
            let mut page = was.clone();
            let got = page.second_start(&args(&["fleet-ui", "--background"]));
            assert_eq!((got, page), (Answer { front: false, hub: Hub::Leave }, was));
        }
    }

    #[test]
    fn only_the_whole_argument_is_quiet() {
        assert!(Page::Opening.second_start(&args(&["/x/--background/fleet-ui", "--background=0"])).front);
    }

    #[test]
    fn a_background_start_says_so_once() {
        assert!(must_say_quiet(true, &args(&["fleet-ui"])));
        assert!(!must_say_quiet(true, &args(&["fleet-ui", "--background"])));
        assert!(!must_say_quiet(false, &args(&["fleet-ui"])));
    }

    #[test]
    fn a_given_hub_address_runs_beside_the_app() {
        assert!(one_copy(false));
        assert!(!one_copy(true));
    }

    #[test]
    fn a_click_in_the_dock_counts_as_a_second_start() {
        assert_eq!(Page::Open(URL.into()).reopened(false), Hub::Check(URL.into()));
        assert_eq!(Page::Failed.reopened(false), Hub::Open);
        assert_eq!(Page::Opening.reopened(false), Hub::Leave);
    }

    #[test]
    fn a_click_in_the_dock_keeps_a_copy_on_its_own_hub_address() {
        let mut page = Page::Open(URL.into());
        assert_eq!(page.reopened(true), Hub::Leave);
        assert_eq!(page, Page::Open(URL.into()));
        assert_eq!(Page::Failed.reopened(true), Hub::Open);
    }
}
