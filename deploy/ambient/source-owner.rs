//! Local source switching contract for the offline ambient service.
//! Adapters must report observations, not infer inactivity from a failed request.
//! Every call runs under the service's single operation lock. Native/remote
//! playback still needs pre-output hooks; monitor() alone is not exclusive routing.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Source { Spotify, Bluetooth }
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Activity { Inactive, Active, Unknown }
#[derive(Clone, Copy, Debug)]
pub struct Observation {
    pub spotify: Activity,
    pub bluetooth: Activity,
    pub alarm: Activity,
}
impl Observation {
    fn ready(self) -> bool {
        self.spotify == Activity::Inactive && self.bluetooth == Activity::Inactive
            && self.alarm == Activity::Inactive
    }
    fn known(self) -> bool {
        self.spotify != Activity::Unknown && self.bluetooth != Activity::Unknown
            && self.alarm != Activity::Unknown
    }
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Asset { White, Soft, Deep }
#[derive(Debug, PartialEq, Eq)]
pub enum Error {
    Unknown, AlarmActive, Unconfirmed, Output, InvalidVolume, Stale, Reserved,
}
pub trait Backend {
    type Player;
    fn observe(&mut self) -> Observation;
    fn stop_source(&mut self, source: Source) -> Result<(), Error>;
    fn launch(&mut self, asset: Asset) -> Result<Self::Player, Error>;
    /// Must wait for the output process to release the audio device.
    /// On failure the handle must remain usable for another stop attempt.
    fn terminate(&mut self, player: &mut Self::Player) -> Result<(), Error>;
    fn alive(&mut self, player: &mut Self::Player) -> bool;
    fn set_volume(&mut self, volume: u8) -> Result<(), Error>;
    fn volume(&mut self) -> Result<u8, Error>;
    /// Pause between observations while a stopped source settles (Bluetooth
    /// disconnect and Spotify pause take a moment to show up).
    fn settle(&mut self) {}
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OutputSource { Spotify, Bluetooth, Alarm }

pub struct Owner<B: Backend> {
    backend: B,
    player: Option<B::Player>,
    asset: Option<Asset>,
    generation: u64,
    reservation: Option<(OutputSource, u64)>,
    released: Option<(OutputSource, u64)>,
    reservation_request: Option<String>,
    released_request: Option<(OutputSource, String)>,
    delegated_spotify: Option<(u64, String)>,
    released_delegation: Option<(u64, String)>,
    delegation_closed: bool,
    /// Sleep timer: when to begin fading out, and the fade in progress.
    deadline: Option<std::time::Instant>,
    fade: Option<(std::time::Instant, u8)>,
}
/// How long the sleep-timer fade-out lasts before playback stops.
pub const FADE: std::time::Duration = std::time::Duration::from_secs(10);
impl<B: Backend> Owner<B> {
    pub fn new(backend: B) -> Self {
        Self { backend, player: None, asset: None, generation: 0, reservation: None, released: None, reservation_request: None, released_request: None, delegated_spotify: None, released_delegation: None, delegation_closed: false, deadline: None, fade: None }
    }
    pub fn state(&self) -> (u64, Option<Asset>) { (self.generation, self.asset) }
    fn revoke(&mut self) -> Result<(), Error> {
        // Invalidate late commands even if stopping fails. Never start a second
        // output while the previous handle has not confirmed termination.
        self.generation = self.generation.checked_add(1).expect("generation exhausted");
        if let Some(player) = &mut self.player { self.backend.terminate(player)?; }
        self.player = None;
        self.asset = None;
        self.deadline = None;
        // A fade lowered the shared speaker volume; put it back once output is gone.
        if let Some((_, original)) = self.fade.take() { let _ = self.backend.set_volume(original); }
        Ok(())
    }
    pub fn stop(&mut self) -> Result<(), Error> { self.revoke() }
    /// A reservation survives observation changes and ordinary ambient stop.
    /// No timeout releases it: the output adapter must confirm its own output
    /// has closed before releasing the ticket. A lost ticket blocks new ambient
    /// playback until recovery; inactivity observations alone cannot release it.
    pub fn reserve(&mut self, source: OutputSource) -> Result<u64, Error> {
        if self.reservation.is_some() { return Err(Error::Reserved); }
        // Alarm owns its separate stop-and-confirm sequence. Normal music
        // sources must not obtain permission while another source is active
        // or its state is unknown. Recheck after ambient termination as well.
        self.check_source_available(source)?;
        self.revoke()?;
        self.check_source_available(source)?;
        let ticket = self.generation;
        self.reservation = Some((source, ticket));
        self.delegation_closed=false;
        Ok(ticket)
    }
    fn check_source_available(&mut self, source: OutputSource) -> Result<(), Error> {
        if source == OutputSource::Alarm { return Ok(()); }
        let observation = self.backend.observe();
        if !observation.known() { return Err(Error::Unknown); }
        if observation.alarm == Activity::Active { return Err(Error::AlarmActive); }
        let other = match source {
            OutputSource::Spotify => observation.bluetooth,
            OutputSource::Bluetooth => observation.spotify,
            OutputSource::Alarm => unreachable!(),
        };
        if other != Activity::Inactive { return Err(Error::Unconfirmed); }
        Ok(())
    }
    /// Repeating an acquisition after a lost response returns the held ticket.
    /// The most recently completed request is rejected on delayed replay.
    pub fn reserve_request(&mut self, source: OutputSource, request: &str) -> Result<u64, Error> {
        if let Some((held_source, ticket)) = self.reservation {
            if held_source == source && self.reservation_request.as_deref() == Some(request) {
                return Ok(ticket);
            }
            return Err(Error::Reserved);
        }
        if self.released_request.as_ref().is_some_and(|(s, id)| *s == source && id == request) {
            return Err(Error::Stale);
        }
        let ticket = self.reserve(source)?;
        self.reservation_request = Some(request.to_owned());
        Ok(ticket)
    }
    /// The alarm keeps its parent grant until its supervised Spotify output
    /// confirms closure. A child grant cannot be obtained as normal Spotify.
    pub fn delegate_spotify(&mut self, parent: u64, request: &str) -> Result<u64, Error> {
        self.match_reservation(OutputSource::Alarm,parent)?;
        if let Some((ticket,id))=&self.delegated_spotify {
            return if id==request {Ok(*ticket)} else {Err(Error::Reserved)};
        }
        if self.delegation_closed{return Err(Error::Stale);}
        if self.released_delegation.as_ref().is_some_and(|(_,id)|id==request) {return Err(Error::Stale);}
        self.check_delegated_source()?;
        self.generation=self.generation.checked_add(1).expect("generation exhausted");
        let ticket=self.generation;
        self.delegated_spotify=Some((ticket,request.to_owned()));
        Ok(ticket)
    }
    /// Seal this parent before stopping its outputs. Existing acquisition IDs
    /// can still recover a lost reply, but checks deny permission to emit audio.
    pub fn close_spotify_delegation(&mut self,parent:u64)->Result<(),Error>{
        self.match_reservation(OutputSource::Alarm,parent)?;
        self.delegation_closed=true;
        Ok(())
    }
    /// Atomically seal the parent and resolve a pending request. None proves
    /// this request cannot acquire now or later under this parent.
    pub fn cancel_spotify_acquisition(&mut self,parent:u64,request:&str)->Result<Option<u64>,Error>{
        if self.reservation!=Some((OutputSource::Alarm,parent)) {
            // Generations never repeat in an instance. A retired parent can
            // never grant a delayed child, and releasing it required no child.
            if parent>0 && parent<=self.generation {return Ok(None);}
            return Err(Error::Stale);
        }
        self.close_spotify_delegation(parent)?;
        Ok(self.delegated_spotify.as_ref().filter(|(_,id)|id==request).map(|(ticket,_)|*ticket))
    }
    fn check_delegated_source(&mut self) -> Result<(), Error> {
        if self.delegation_closed{return Err(Error::Stale);}
        let observation=self.backend.observe();
        if !observation.known(){return Err(Error::Unknown);}
        if observation.bluetooth!=Activity::Inactive{return Err(Error::Unconfirmed);}
        Ok(())
    }
    pub fn check_reservation(&mut self, source: OutputSource, ticket: u64) -> Result<(), Error> {
        if source==OutputSource::Spotify && self.delegated_spotify.as_ref().is_some_and(|(held,_)|*held==ticket) {
            if !matches!(self.reservation,Some((OutputSource::Alarm,_))){return Err(Error::Stale);}
            return self.check_delegated_source();
        }

        self.match_reservation(source, ticket)?;
        self.check_source_available(source)
    }
    fn match_reservation(&self, source: OutputSource, ticket: u64) -> Result<(), Error> {
        if self.reservation != Some((source, ticket)) { return Err(Error::Stale); }
        Ok(())
    }
    pub fn release(&mut self, source: OutputSource, ticket: u64) -> Result<(), Error> {
        if source==OutputSource::Spotify {
            if self.delegated_spotify.as_ref().is_some_and(|(held,_)|*held==ticket) {
                self.released_delegation=self.delegated_spotify.take();
                return Ok(());
            }
            if self.released_delegation.as_ref().is_some_and(|(held,_)|*held==ticket){return Ok(());}
        }
        if source==OutputSource::Alarm && self.reservation==Some((source,ticket)) && self.delegated_spotify.is_some(){return Err(Error::Reserved);}

        if self.reservation.is_none() && self.released == Some((source, ticket)) { return Ok(()); }
        // Release remains possible after observations become unavailable.
        self.match_reservation(source, ticket)?;
        self.reservation = None;
        self.released_request = self.reservation_request.take().map(|id| (source, id));
        self.released = Some((source, ticket));
        Ok(())
    }
    pub fn start(&mut self, asset: Asset) -> Result<u64, Error> {
        if let Some((source, _)) = self.reservation {
            // A user switch away from Spotify: ask it to pause. Its output
            // supervisor releases the ticket once the sink has closed, and the
            // caller retries; this command never waits inside the serial loop.
            if source == OutputSource::Spotify && self.delegated_spotify.is_none() {
                self.backend.stop_source(Source::Spotify)?;
            }
            return Err(Error::Reserved);
        }
        let initial = self.backend.observe();
        if !initial.known() { self.revoke()?; return Err(Error::Unknown); }
        if initial.alarm == Activity::Active { self.revoke()?; return Err(Error::AlarmActive); }
        self.revoke()?;
        for (source, activity) in [(Source::Spotify,initial.spotify),(Source::Bluetooth,initial.bluetooth)] {
            if activity == Activity::Active { self.backend.stop_source(source)?; }
        }
        // Acknowledging a pause is not evidence that audio has stopped: wait for
        // the observation itself to report both sources idle, within a bound.
        let mut ready = self.backend.observe().ready();
        for _ in 0..10 {
            if ready { break; }
            self.backend.settle();
            ready = self.backend.observe().ready();
        }
        if !ready { return Err(Error::Unconfirmed); }
        let player = self.backend.launch(asset)?;
        self.player = Some(player);
        self.asset = Some(asset);
        // Re-check after startup. A source may have changed during launch.
        if !self.backend.observe().ready() {
            self.revoke()?;
            return Err(Error::Unconfirmed);
        }
        self.monitor()?;
        if self.player.is_none() { return Err(Error::Output); }
        Ok(self.generation)
    }
    /// Start with an optional sleep timer in minutes (1..=720).
    pub fn start_timed(&mut self, asset: Asset, minutes: Option<u32>, now: std::time::Instant) -> Result<u64, Error> {
        if minutes.is_some_and(|m| m == 0 || m > 720) { return Err(Error::InvalidVolume); }
        let generation = self.start(asset)?;
        self.deadline = minutes.map(|m| now + std::time::Duration::from_secs(u64::from(m) * 60));
        Ok(generation)
    }
    /// Seconds until the timer starts fading, or None without a timer.
    pub fn remaining(&self, now: std::time::Instant) -> Option<u64> {
        if self.fade.is_some() { return Some(0); }
        self.deadline.map(|d| d.saturating_duration_since(now).as_secs())
    }
    /// Periodic work: source monitoring plus the sleep-timer fade.
    pub fn tick(&mut self, now: std::time::Instant) -> Result<(), Error> {
        self.monitor()?;
        if self.player.is_none() { return Ok(()); }
        match (self.deadline, self.fade) {
            (Some(deadline), None) if now >= deadline => {
                let original = self.backend.volume()?;
                self.fade = Some((now, original));
            }
            _ => {}
        }
        if let Some((started, original)) = self.fade {
            let elapsed = now.saturating_duration_since(started);
            if elapsed >= FADE { return self.revoke(); }
            let left = 1.0 - elapsed.as_secs_f64() / FADE.as_secs_f64();
            self.backend.set_volume((f64::from(original) * left).round() as u8)?;
        }
        Ok(())
    }
    pub fn monitor(&mut self) -> Result<(), Error> {
        if self.player.is_none() { return Ok(()); }
        if !self.backend.observe().ready() { return self.revoke(); }
        let alive = self.backend.alive(self.player.as_mut().unwrap());
        if !alive { self.revoke()?; return Err(Error::Output); }
        Ok(())
    }
    pub fn set_volume(&mut self, generation: u64, volume: u32) -> Result<(), Error> {
        if volume > 100 { return Err(Error::InvalidVolume); }
        if generation != self.generation || self.player.is_none() { return Err(Error::Stale); }
        self.monitor()?;
        if generation != self.generation || self.player.is_none() { return Err(Error::Stale); }
        self.backend.set_volume(volume as u8)?;
        if self.backend.volume()? != volume as u8 { return Err(Error::Unconfirmed); }
        Ok(())
    }
    /// Called before an alarm or another coordinated source opens its output.
    pub fn before_other_output(&mut self) -> Result<(), Error> { self.revoke() }
}

impl<B: Backend> Drop for Owner<B> {
    fn drop(&mut self) {
        if let Some(player)=&mut self.player { let _=self.backend.terminate(player); }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::VecDeque;
    const QUIET: Observation = Observation {spotify:Activity::Inactive,bluetooth:Activity::Inactive,alarm:Activity::Inactive};
    struct Fake {
        observations: VecDeque<Observation>, events: Vec<String>, last: Observation,
        terminate_fails: bool, pause_effective: bool, alive: bool, volume: u8,
        readback: Option<u8>,
    }
    impl Default for Fake {
        fn default() -> Self { Self {observations:VecDeque::new(),events:vec![],last:QUIET,
            terminate_fails:false,pause_effective:true,alive:true,volume:20,readback:None} }
    }
    impl Backend for Fake {
        type Player = u8;
        fn observe(&mut self) -> Observation {self.last=self.observations.pop_front().unwrap_or(self.last);self.last}
        fn stop_source(&mut self, source:Source)->Result<(),Error>{
            self.events.push(format!("stop:{source:?}"));
            if self.pause_effective { match source {Source::Spotify=>self.last.spotify=Activity::Inactive,Source::Bluetooth=>self.last.bluetooth=Activity::Inactive} }
            Ok(())
        }
        fn launch(&mut self,asset:Asset)->Result<u8,Error>{self.events.push(format!("launch:{asset:?}"));Ok(1)}
        fn terminate(&mut self,_:&mut u8)->Result<(),Error>{self.events.push("terminate".into());if self.terminate_fails{Err(Error::Output)}else{Ok(())}}
        fn alive(&mut self,_:&mut u8)->bool{self.alive}
        fn set_volume(&mut self,v:u8)->Result<(),Error>{self.events.push(format!("volume:{v}"));self.volume=v;Ok(())}
        fn volume(&mut self)->Result<u8,Error>{Ok(self.readback.unwrap_or(self.volume))}
    }
    #[test]
    fn switch_stops_observed_sources_before_launch_never_resumes() {
        let fake=Fake {last:Observation{spotify:Activity::Active,bluetooth:Activity::Active,..QUIET},..Fake::default()};
        let mut owner=Owner::new(fake);
        let generation=owner.start(Asset::Deep).unwrap();
        owner.set_volume(generation,0).unwrap();
        owner.stop().unwrap();
        assert_eq!(owner.backend.events,vec!["stop:Spotify","stop:Bluetooth","launch:Deep","volume:0","terminate"]);
        assert_eq!(owner.state().1,None);
        assert_eq!(owner.set_volume(generation,50),Err(Error::Stale));
    }
    #[test]
    fn start_over_spotify_pauses_it_and_asks_for_retry() {
        let mut owner=Owner::new(Fake::default());
        let ticket=owner.reserve(OutputSource::Spotify).unwrap();
        assert_eq!(owner.start(Asset::Soft),Err(Error::Reserved));
        assert!(owner.backend.events.contains(&"stop:Spotify".to_string()));
        owner.release(OutputSource::Spotify,ticket).unwrap();
        assert!(owner.start(Asset::Soft).is_ok());
        let alarm=Owner::new(Fake::default()).reserve(OutputSource::Alarm);
        assert!(alarm.is_ok());
    }
    #[test]
    fn launch_waits_for_a_slow_disconnect_to_show_idle() {
        // Bluetooth still reports connected for two observations after disconnect.
        let busy=Observation{bluetooth:Activity::Active,..QUIET};
        let mut fake=Fake{last:busy,pause_effective:false,..Fake::default()};
        fake.observations=VecDeque::from([busy,busy,busy,QUIET]);
        let mut owner=Owner::new(fake);
        assert!(owner.start(Asset::Deep).is_ok());
        assert_eq!(owner.backend.events,vec!["stop:Bluetooth","launch:Deep"]);
    }
    #[test]
    fn unknown_alarm_or_unconfirmed_pause_never_launches() {
        for activity in [Activity::Unknown,Activity::Active] {
            let mut owner=Owner::new(Fake{last:Observation{alarm:activity,..QUIET},..Fake::default()});
            assert_eq!(owner.start(Asset::White),Err(if activity==Activity::Unknown{Error::Unknown}else{Error::AlarmActive}));
            assert!(owner.backend.events.is_empty());
        }
        let mut owner=Owner::new(Fake{last:Observation{spotify:Activity::Active,..QUIET},pause_effective:false,..Fake::default()});
        assert_eq!(owner.start(Asset::Soft),Err(Error::Unconfirmed));
        assert_eq!(owner.backend.events,vec!["stop:Spotify"]);
    }
    #[test]
    fn post_launch_race_revokes_and_alarm_preempts_without_resume() {
        let mut owner=Owner::new(Fake::default());
        owner.backend.observations=VecDeque::from([QUIET,QUIET,Observation{alarm:Activity::Active,..QUIET}]);
        assert_eq!(owner.start(Asset::Soft),Err(Error::Unconfirmed));
        assert_eq!(owner.backend.events,vec!["launch:Soft","terminate"]);
        owner.backend.last=QUIET;
        let generation=owner.start(Asset::White).unwrap();
        owner.before_other_output().unwrap();
        assert_eq!(owner.set_volume(generation,20),Err(Error::Stale));
        assert_eq!(owner.state().1,None);
    }
    #[test]
    fn sleep_timer_fades_then_stops_and_restores_volume() {
        let start = std::time::Instant::now();
        let mut owner = Owner::new(Fake { volume: 40, ..Fake::default() });
        owner.start_timed(Asset::Soft, Some(30), start).unwrap();
        assert_eq!(owner.remaining(start), Some(1800));
        owner.tick(start + std::time::Duration::from_secs(1799)).unwrap();
        assert!(owner.state().1.is_some());
        let fade = start + std::time::Duration::from_secs(1800);
        owner.tick(fade).unwrap();
        owner.tick(fade + std::time::Duration::from_secs(5)).unwrap();
        assert_eq!(owner.backend.volume, 20);
        owner.tick(fade + FADE).unwrap();
        assert!(owner.state().1.is_none());
        assert_eq!(owner.backend.volume, 40, "volume restored after the fade");
        assert_eq!(owner.remaining(fade + FADE), None);
        assert!(owner.start_timed(Asset::Soft, Some(0), start).is_err());
    }
    #[test]
    fn failed_termination_retains_handle_and_forbids_second_output() {
        let mut owner=Owner::new(Fake::default());
        owner.start(Asset::White).unwrap();
        owner.backend.terminate_fails=true;
        assert_eq!(owner.start(Asset::Deep),Err(Error::Output));
        assert_eq!(owner.backend.events,vec!["launch:White","terminate"]);
        assert!(owner.player.is_some());
        owner.backend.terminate_fails=false;
        owner.stop().unwrap();
        assert!(owner.player.is_none());
    }
    #[test]
    fn cancellation_of_retired_parent_cannot_seal_current_parent() {
        let mut owner=Owner::new(Fake::default());
        let old=owner.reserve(OutputSource::Alarm).unwrap();
        owner.release(OutputSource::Alarm,old).unwrap();
        assert_eq!(owner.cancel_spotify_acquisition(old,"old"),Ok(None));
        let current=owner.reserve(OutputSource::Alarm).unwrap();
        assert_eq!(owner.cancel_spotify_acquisition(old,"old"),Ok(None));
        assert_eq!(owner.cancel_spotify_acquisition(0,"invalid"),Err(Error::Stale));
        assert_eq!(owner.cancel_spotify_acquisition(current+1,"future"),Err(Error::Stale));
        assert!(owner.delegate_spotify(current,"current").is_ok());
    }

    #[test]
    fn cancellation_resolves_ungranted_and_lost_reply_requests() {
        let mut owner=Owner::new(Fake::default());
        let parent=owner.reserve(OutputSource::Alarm).unwrap();
        assert_eq!(owner.cancel_spotify_acquisition(parent+1,"pending"),Err(Error::Stale));
        assert_eq!(owner.cancel_spotify_acquisition(parent,"pending"),Ok(None));
        assert_eq!(owner.cancel_spotify_acquisition(parent,"pending"),Ok(None));
        assert_eq!(owner.delegate_spotify(parent,"pending"),Err(Error::Stale));
        owner.release(OutputSource::Alarm,parent).unwrap();
        let parent=owner.reserve(OutputSource::Alarm).unwrap();
        let child=owner.delegate_spotify(parent,"lost").unwrap();
        assert_eq!(owner.cancel_spotify_acquisition(parent,"other"),Ok(None));
        assert_eq!(owner.cancel_spotify_acquisition(parent,"lost"),Ok(Some(child)));
        assert_eq!(owner.check_reservation(OutputSource::Spotify,child),Err(Error::Stale));
        assert_eq!(owner.release(OutputSource::Alarm,parent),Err(Error::Reserved));
        owner.release(OutputSource::Spotify,child).unwrap();
        assert_eq!(owner.cancel_spotify_acquisition(parent,"lost"),Ok(None));
        assert_eq!(owner.delegate_spotify(parent,"lost"),Err(Error::Stale));
    }

    #[test]
    fn closing_alarm_delegation_denies_audio_but_recovers_lost_child_reply() {
        let mut owner=Owner::new(Fake::default());
        let parent=owner.reserve(OutputSource::Alarm).unwrap();
        let child=owner.delegate_spotify(parent,"lost-reply").unwrap();
        assert_eq!(owner.close_spotify_delegation(parent+1),Err(Error::Stale));
        assert_eq!(owner.check_reservation(OutputSource::Spotify,child),Ok(()));
        owner.close_spotify_delegation(parent).unwrap();
        owner.close_spotify_delegation(parent).unwrap();
        assert_eq!(owner.delegate_spotify(parent,"lost-reply"),Ok(child));
        assert_eq!(owner.delegate_spotify(parent,"new-child"),Err(Error::Reserved));
        assert_eq!(owner.check_reservation(OutputSource::Spotify,child),Err(Error::Stale));
        assert_eq!(owner.release(OutputSource::Alarm,parent),Err(Error::Reserved));
        owner.release(OutputSource::Spotify,child).unwrap();
        assert_eq!(owner.delegate_spotify(parent,"new-child"),Err(Error::Stale));
        owner.release(OutputSource::Alarm,parent).unwrap();
        let next=owner.reserve(OutputSource::Alarm).unwrap();
        assert_eq!(owner.close_spotify_delegation(parent),Err(Error::Stale));
        assert!(owner.delegate_spotify(next,"fresh-child").is_ok());
    }

    #[test]
    fn alarm_pause_resume_uses_new_child_and_cleanup_seals_late_resume() {
        let mut owner=Owner::new(Fake::default());
        let parent=owner.reserve(OutputSource::Alarm).unwrap();
        owner.backend.last.alarm=Activity::Active;
        let first=owner.delegate_spotify(parent,"first-output").unwrap();
        assert_eq!(owner.release(OutputSource::Alarm,parent),Err(Error::Reserved));
        owner.release(OutputSource::Spotify,first).unwrap();
        assert_eq!(owner.delegate_spotify(parent,"first-output"),Err(Error::Stale));
        let resumed=owner.delegate_spotify(parent,"resumed-output").unwrap();
        assert_ne!(first,resumed);
        assert_eq!(owner.check_reservation(OutputSource::Spotify,resumed),Ok(()));
        owner.close_spotify_delegation(parent).unwrap();
        assert_eq!(owner.check_reservation(OutputSource::Spotify,resumed),Err(Error::Stale));
        assert_eq!(owner.delegate_spotify(parent,"late-resume"),Err(Error::Reserved));
        assert_eq!(owner.release(OutputSource::Alarm,parent),Err(Error::Reserved));
        owner.release(OutputSource::Spotify,resumed).unwrap();
        assert_eq!(owner.delegate_spotify(parent,"late-resume"),Err(Error::Stale));
        owner.release(OutputSource::Alarm,parent).unwrap();
    }

    #[test]
    fn alarm_delegates_one_spotify_output_and_waits_for_its_release() {
        let mut owner=Owner::new(Fake::default());
        let parent=owner.reserve(OutputSource::Alarm).unwrap();
        owner.backend.last.alarm=Activity::Active;
        assert_eq!(owner.reserve_request(OutputSource::Spotify,"ordinary"),Err(Error::Reserved));
        assert_eq!(owner.delegate_spotify(parent+1,"child"),Err(Error::Stale));
        let child=owner.delegate_spotify(parent,"child").unwrap();
        assert_ne!(parent,child);
        assert_eq!(owner.delegate_spotify(parent,"child"),Ok(child));
        assert_eq!(owner.delegate_spotify(parent,"competitor"),Err(Error::Reserved));
        assert_eq!(owner.check_reservation(OutputSource::Spotify,child),Ok(()));
        assert_eq!(owner.release(OutputSource::Alarm,parent),Err(Error::Reserved));
        owner.backend.last.bluetooth=Activity::Active;
        assert_eq!(owner.check_reservation(OutputSource::Spotify,child),Err(Error::Unconfirmed));
        owner.backend.last.bluetooth=Activity::Unknown;
        assert_eq!(owner.check_reservation(OutputSource::Spotify,child),Err(Error::Unknown));
        assert_eq!(owner.release(OutputSource::Alarm,parent),Err(Error::Reserved));
        owner.release(OutputSource::Spotify,child).unwrap();
        owner.release(OutputSource::Spotify,child).unwrap();
        assert_eq!(owner.delegate_spotify(parent,"child"),Err(Error::Stale));
        assert_eq!(owner.check_reservation(OutputSource::Spotify,child),Err(Error::Stale));
        owner.release(OutputSource::Alarm,parent).unwrap();
        assert_eq!(owner.delegate_spotify(parent,"new"),Err(Error::Stale));
        owner.backend.last=QUIET;
        owner.start(Asset::Deep).unwrap();
    }

    #[test]
    fn reservation_blocks_ambient_until_matching_release_even_after_stop() {
        let mut owner=Owner::new(Fake::default());
        owner.start(Asset::White).unwrap();
        let ticket=owner.reserve(OutputSource::Spotify).unwrap();
        assert_eq!(owner.state().1,None);
        assert_eq!(owner.backend.events,vec!["launch:White","terminate"]);
        assert_eq!(owner.start(Asset::Deep),Err(Error::Reserved));
        assert_eq!(owner.reserve(OutputSource::Alarm),Err(Error::Reserved));
        owner.stop().unwrap();
        assert_eq!(owner.start(Asset::Soft),Err(Error::Reserved));
        assert_eq!(owner.release(OutputSource::Bluetooth,ticket),Err(Error::Stale));
        assert_eq!(owner.release(OutputSource::Spotify,ticket+1),Err(Error::Stale));
        owner.release(OutputSource::Spotify,ticket).unwrap();
        let next=owner.reserve(OutputSource::Spotify).unwrap();
        assert_ne!(next,ticket);
        assert_eq!(owner.release(OutputSource::Spotify,ticket),Err(Error::Stale));
        owner.release(OutputSource::Spotify,next).unwrap();
        owner.start(Asset::Deep).unwrap();
    }
    #[test]
    fn reservation_is_not_granted_when_ambient_stop_fails() {
        let mut owner=Owner::new(Fake::default());
        owner.start(Asset::Soft).unwrap();
        owner.backend.terminate_fails=true;
        assert_eq!(owner.reserve(OutputSource::Alarm),Err(Error::Output));
        assert!(owner.reservation.is_none());
        assert_eq!(owner.state().1,Some(Asset::Soft));
        owner.backend.terminate_fails=false;
        let ticket=owner.reserve(OutputSource::Alarm).unwrap();
        owner.release(OutputSource::Alarm,ticket).unwrap();
    }
    #[test]
    fn monitoring_unknown_dead_output_and_volume_readback() {
        let mut owner=Owner::new(Fake::default());
        let generation=owner.start(Asset::Soft).unwrap();
        assert_eq!(owner.set_volume(generation,101),Err(Error::InvalidVolume));
        owner.backend.readback=Some(21);
        assert_eq!(owner.set_volume(generation,20),Err(Error::Unconfirmed));
        owner.backend.last.bluetooth=Activity::Unknown;
        owner.monitor().unwrap();
        assert_eq!(owner.state().1,None);
        owner.backend.last=QUIET;
        owner.start(Asset::Deep).unwrap();
        owner.backend.alive=false;
        assert_eq!(owner.monitor(),Err(Error::Output));
        assert_eq!(owner.state().1,None);
    }
    #[test]
    fn music_reservation_rejects_competing_or_unknown_sources() {
        for source in [OutputSource::Spotify, OutputSource::Bluetooth] {
            for observation in [
                Observation{spotify:Activity::Unknown,..QUIET},
                Observation{bluetooth:Activity::Unknown,..QUIET},
                Observation{alarm:Activity::Unknown,..QUIET},
                Observation{alarm:Activity::Active,..QUIET},
                match source {
                    OutputSource::Spotify=>Observation{bluetooth:Activity::Active,..QUIET},
                    _=>Observation{spotify:Activity::Active,..QUIET},
                },
            ] {
                let mut owner=Owner::new(Fake{last:observation,..Fake::default()});
                assert!(owner.reserve(source).is_err());
                assert!(owner.reservation.is_none());
                assert!(owner.backend.events.is_empty());
            }
        }
    }
    #[test]
    fn source_change_during_ambient_stop_prevents_grant() {
        let mut owner=Owner::new(Fake::default());
        owner.start(Asset::Soft).unwrap();
        owner.backend.observations=VecDeque::from([
            QUIET,Observation{bluetooth:Activity::Active,..QUIET},
        ]);
        assert_eq!(owner.reserve(OutputSource::Spotify),Err(Error::Unconfirmed));
        assert!(owner.reservation.is_none());
        assert_eq!(owner.state().1,None);
        owner.backend.last=QUIET;
        assert!(owner.reserve(OutputSource::Spotify).is_ok());
    }

    #[test]
    fn ongoing_music_check_fails_on_conflict_without_abandoning_ticket() {
        for source in [OutputSource::Spotify,OutputSource::Bluetooth] {
            let mut owner=Owner::new(Fake::default());
            let ticket=owner.reserve(source).unwrap();
            assert_eq!(owner.check_reservation(source,ticket),Ok(()));
            owner.backend.last.alarm=Activity::Active;
            assert_eq!(owner.check_reservation(source,ticket),Err(Error::AlarmActive));
            assert_eq!(owner.start(Asset::Soft),Err(Error::Reserved));
            assert_eq!(owner.reservation,Some((source,ticket)));
            owner.backend.last.alarm=Activity::Unknown;
            assert_eq!(owner.check_reservation(source,ticket),Err(Error::Unknown));
            owner.release(source,ticket).unwrap();
            assert!(owner.reservation.is_none());
        }
    }

}
