import sys, types, unittest
for name in ('alarm_payload','native_status','native_control'):
    m=types.ModuleType(name); sys.modules[name]=m
sys.modules['alarm_payload'].normalize_alarm=lambda x:x
sys.modules['native_status'].reconcile=lambda x:{}
sys.modules['native_control'].operate=lambda *a:None
q=types.ModuleType('mipod_core.queue_snapshot'); q.queue_snapshot=lambda x:x; q.normalize_queue_edit=lambda x:x
sys.modules['mipod_core']=types.ModuleType('mipod_core'); sys.modules['mipod_core.queue_snapshot']=q
import agent

class Fake:
    def __init__(s, speaker, spotify): s.speaker, s.spotify, s.writes = speaker, spotify, []
    def read(s): return s.speaker, s.spotify
    def write(s, speaker=None, spotify=None):
        s.writes.append((speaker, spotify))
        if speaker is not None: s.speaker = speaker
        if spotify is not None: s.spotify = spotify

class VolumeSync(unittest.TestCase):
    def setUp(s):
        agent.volume_state.update(speaker=None, spotify=None, level=None)
    def run_with(s, fake):
        agent.read_volumes, agent.write_volumes = fake.read, fake.write
        agent.align_once()
    def test_mapping_is_continuous_and_inverse(s):
        for level in range(101):
            sp, sv = agent.targets_of(level)
            s.assertEqual(agent.level_of(sp, sv), level)
        s.assertEqual(agent.targets_of(30), (4, 100))
    def test_first_sight_never_gets_louder(s):
        f = Fake(30, 30); s.run_with(f)
        s.assertEqual((f.speaker, f.spotify), (4, 50))
    def test_speaker_change_leads(s):
        f = Fake(4, 60); s.run_with(f); s.assertEqual(f.writes, [])
        f.speaker = 40; s.run_with(f)
        s.assertEqual((f.speaker, f.spotify), (40, 100))
    def test_night_mode_lowering_is_kept(s):
        f = Fake(50, 100); s.run_with(f)
        f.speaker = 4; s.run_with(f)
        s.assertEqual((f.speaker, f.spotify), (4, 100)); s.assertEqual(f.writes, [])
    def test_phone_app_spotify_change_scales_level(s):
        f = Fake(52, 100); s.run_with(f)          # level 65
        f.spotify = 50; s.run_with(f)             # halve -> level 32 (65*0.5, round half even)
        s.assertEqual(agent.level_of(f.speaker, f.spotify), 32)
        s.assertEqual(f.spotify, 100)
    def test_set_level(s):
        f = Fake(4, 100); agent.write_volumes = f.write
        agent.set_level(9); s.assertEqual((f.speaker, f.spotify), (4, 30))
        agent.set_level(100); s.assertEqual((f.speaker, f.spotify), (100, 100))
unittest.main()
