import tempfile
import unittest
from pathlib import Path
from engine import (arm, advance, guard, new_state, open_trade, process_bar,
                    equity, risk, save, restore, DURATION, SYMBOLS)
from market import Bar, closed_bars

class LabTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state()
        self.events = []
        self.prices = dict.fromkeys(SYMBOLS, 100.)

    def test_clock(self):
        with self.assertRaises(ValueError):
            arm(self.state, self.events, 123)
        self.state['validation']['ok'] = True
        arm(self.state, self.events, 123)
        self.assertEqual(self.state['end'] - self.state['start'], DURATION)
        self.assertEqual(DURATION, 336*3600)
        with self.assertRaises(ValueError):
            arm(self.state, self.events, 555)

    def test_risk(self):
        for i, symbol in enumerate(SYMBOLS[:4]):
            open_trade(self.state, self.events, symbol, (-1)**i, 100, 2, 0, self.prices)
        from engine import rebalance_stops
        rebalance_stops(self.state, self.events, self.prices, 0)
        risks = [risk(p,100) for p in self.state['positions'].values()]
        balance = equity(self.state,self.prices)
        self.assertEqual(len(risks),3)
        self.assertLessEqual(max(risks), balance*.015+1e-8)
        self.assertLessEqual(sum(risks), balance*.045+1e-8)

    def test_stop_first(self):
        open_trade(self.state,self.events,'BTC',1,100,2,0,self.prices)
        bars = dict.fromkeys(SYMBOLS, Bar(0,100,120,80,101))
        process_bar(self.state,self.events,bars,0)
        self.assertEqual(self.events[-1]['reason'],'STOP')

    def test_drawdown(self):
        self.state['cash']=3600
        self.assertFalse(guard(self.state,self.events,self.prices,300))
        self.assertEqual(self.state['status'],'HALTED')

    def test_finish(self):
        self.state.update(status='ACTIVE',cursor=300,end=600)
        advance(self.state,self.events,dict.fromkeys(SYMBOLS,{300:Bar(300,100,100,100,100)}),900)
        self.assertEqual((self.state['status'],self.state['stopped']),('COMPLETED',600))

    def test_journal(self):
        with tempfile.TemporaryDirectory() as root:
            save(root,self.state,self.events)
            self.assertEqual(restore(root),(self.state,self.events))
            Path(root,'journal.jsonl').write_text('{}\n')
            with self.assertRaises(ValueError):
                restore(root)

    def test_closed_only(self):
        bars=closed_bars([[0,1,1,1,1],[300,2,2,2,2]],300,300)
        self.assertEqual(set(bars),{0})
