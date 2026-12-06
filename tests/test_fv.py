import importlib.util
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FV_PATH = REPO_ROOT / "skills" / "formal-verification" / "scripts" / "fv.py"

spec = importlib.util.spec_from_file_location("fv", FV_PATH)
fv = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(fv)


class TestFvGeneralization(unittest.TestCase):
    def test_python_function_and_method_fingerprints(self) -> None:
        src1 = '''
class Coordinator:
    # comment
    async def renew(self, epoch: int) -> bool:
        if epoch < self.epoch:  # stale
            return False
        self.epoch = epoch
        return True

def helper(x):
    return x + 1
'''
        src2 = '''
class Coordinator:
    async def renew(self, epoch: int) -> bool:
        # rewritten comment, same logic
        if epoch < self.epoch:
            return False

        self.epoch = epoch
        return True

def helper(x):
    return x + 2
'''
        h1 = fv.function_fingerprint(src1, "Coordinator.renew", lang="python")
        h2 = fv.function_fingerprint(src2, "Coordinator.renew", lang="python")
        self.assertEqual(h1, h2)

        hh1 = fv.function_fingerprint(src1, "helper", lang="python")
        hh2 = fv.function_fingerprint(src2, "helper", lang="python")
        self.assertNotEqual(hh1, hh2)

    def test_typescript_function_arrow_and_method(self) -> None:
        src1 = '''
export async function commitTx<T>(id: string): Promise<T> {
  // comment
  return apply(id);
}

export const abortTx = (id: string): void => {
  cleanup(id);
};

class LeaseStore {
  public async acquire(owner: string): Promise<boolean> {
    return owner.length > 0;
  }
}
'''
        src2 = '''
export async function commitTx<T>(id: string): Promise<T> {
  /* different comment */
  return apply(id);
}

export const abortTx = (id: string): void => {
  cleanup(id);
  notify(id);
};

class LeaseStore {
  public async acquire(owner: string): Promise<boolean> {
    return owner.length > 0; // trailing note
  }
}
'''
        self.assertEqual(
            fv.function_fingerprint(src1, "commitTx", lang="js"),
            fv.function_fingerprint(src2, "commitTx", lang="js"),
        )
        self.assertNotEqual(
            fv.function_fingerprint(src1, "abortTx", lang="js"),
            fv.function_fingerprint(src2, "abortTx", lang="js"),
        )
        self.assertEqual(
            fv.function_fingerprint(src1, "LeaseStore.acquire", lang="js"),
            fv.function_fingerprint(src2, "LeaseStore.acquire", lang="js"),
        )

    def test_rust_function_and_impl_method(self) -> None:
        src1 = '''
pub struct RaftNode { term: u64 }

impl RaftNode {
    pub fn vote(&mut self, term: u64) -> bool {
        // check term
        if term < self.term { return false; }
        self.term = term;
        true
    }
}

fn free_check<T: Copy>(x: T) -> T { x }
'''
        src2 = '''
pub struct RaftNode { term: u64 }

impl RaftNode {
    pub fn vote(&mut self, term: u64) -> bool {
        /* updated comment */
        if term < self.term {
            return false;
        }
        self.term = term;
        true
    }
}

fn free_check<T: Copy>(x: T) -> T { x }
'''
        self.assertEqual(
            fv.function_fingerprint(src1, "RaftNode::vote", lang="rust"),
            fv.function_fingerprint(src2, "RaftNode::vote", lang="rust"),
        )
        self.assertEqual(
            fv.function_fingerprint(src1, "free_check", lang="rust"),
            fv.function_fingerprint(src2, "free_check", lang="rust"),
        )

    def test_whole_file_fallback_and_repo_wide_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "services" / "lease" / "formal").mkdir(parents=True)
            (repo / "services" / "lease" / "formal" / "manifest.json").write_text('{"models": []}\n')
            # Ignored dirs should be skipped
            (repo / "node_modules" / "pkg" / "formal").mkdir(parents=True)
            (repo / "node_modules" / "pkg" / "formal" / "manifest.json").write_text('{"models": []}\n')
            (repo / "config.yaml").write_text("quorum: 3\ntimeout_ms: 500\n")

            dirs = fv.find_model_dirs(str(repo))
            self.assertEqual(dirs, ["services/lease/formal"])

            src = fv.Source(str(repo))
            cover = {"file": "config.yaml", "action": "Bounds"}
            self.assertEqual(fv.cover_key(cover), "config.yaml")
            h1 = fv.cover_fingerprint(src, cover)
            (repo / "config.yaml").write_text("quorum: 5\ntimeout_ms: 500\n")
            h2 = fv.cover_fingerprint(src, cover)
            self.assertNotEqual(h1, h2)

    def test_mem_total_mb_returns_positive_int(self) -> None:
        mem = fv._mem_total_mb()
        self.assertIsNotNone(mem)
        self.assertGreater(mem, 256)

    def test_cache_dir_generic_name(self) -> None:
        self.assertEqual(Path(fv.cache_dir()).name, "formal-verification")


if __name__ == "__main__":
    unittest.main()
