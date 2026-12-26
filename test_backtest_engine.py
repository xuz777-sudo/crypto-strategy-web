import unittest
import numpy as np
import pandas as pd
from backtest_engine import _frame, run_backtest, BacktestConfig
from smc_engine import detect_swings, analyze_smc

class BacktestTest(unittest.TestCase):
    def setUp(self):
        n=360
        t=np.arange(n)
        close=100+0.035*t+3*np.sin(t/5)
        self.df=pd.DataFrame(dict(startTime=pd.date_range("2025-01-01",periods=n,freq="5min",tz="UTC"),open=close-0.1,high=close+0.4,low=close-0.4,close=close,volume=np.full(n,100.0)))
    def test_pivots_and_no_lookahead(self):
        x=_frame(self.df)
        for side,name in [("high","CONF_HIGH"),("low","CONF_LOW")]:
            rows=x[x[f"swing_{side}_confirmed_at"].notna()]
            self.assertGreater(len(rows),0)
            first=rows.iloc[0]
            i=int(first[f"swing_{side}_confirmed_at"])
            self.assertTrue(x[name].iloc[:i].isna().all())
            self.assertEqual(x[name].iloc[i], first[f"swing_{side}"])
        cols=["CONF_HIGH","CONF_LOW","LONG_SIGNAL","SHORT_SIGNAL","ATR14"]
        for n in (80,141,289):
            pd.testing.assert_frame_equal(x[cols].iloc[:n],_frame(self.df.iloc[:n])[cols])
    def test_empty_and_backtest(self):
        t,s=run_backtest(pd.DataFrame(),BacktestConfig())
        self.assertTrue(t.empty)
        self.assertEqual(s["trades"],0)
        t,s=run_backtest(self.df,BacktestConfig())
        self.assertEqual(len(t),s["trades"])
        self.assertEqual(analyze_smc(self.df)["bars"],len(self.df))
    def test_trade_atr_known_at_entry(self):
        from unittest.mock import patch
        x=_frame(self.df.iloc[:100])
        x["LONG_SIGNAL"]=False
        x["SHORT_SIGNAL"]=False
        x.loc[79,"LONG_SIGNAL"]=True
        x.loc[79,"ATR14"]=2
        x.loc[80,"ATR14"]=99
        with patch("backtest_engine._frame",return_value=x):
            t,s=run_backtest(self.df.iloc[:100],BacktestConfig())
        self.assertEqual(s["trades"],1)
        self.assertAlmostEqual(t.iloc[0]["entry"]-t.iloc[0]["stop"],2.4)
if __name__=="__main__":
    unittest.main()
