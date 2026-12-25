defmodule Sw4rm.AckManagerTest do
  use ExUnit.Case, async: true

  import ExUnit.CaptureLog

  alias Sw4rm.AckManager

  setup do
    {:ok, am} = AckManager.start_link(agent_id: "test-agent", ack_timeout_seconds: 1)
    %{am: am}
  end

  describe "track_outgoing/2" do
    test "tracks new outgoing message", %{am: am} do
      assert {:ok, record} = AckManager.track_outgoing(am, "msg-1")
      assert record.message_id == "msg-1"
      assert record.direction == :out
      assert record.stage == :unspecified
    end

    test "rejects duplicate", %{am: am} do
      AckManager.track_outgoing(am, "msg-1")
      assert {:error, {:already_tracked, "msg-1"}} = AckManager.track_outgoing(am, "msg-1")
    end
  end

  describe "track_incoming/2" do
    test "tracks new incoming message", %{am: am} do
      assert {:ok, record} = AckManager.track_incoming(am, "msg-2")
      assert record.direction == :in
      assert record.stage == :received
    end

    test "rejects duplicate", %{am: am} do
      AckManager.track_incoming(am, "msg-2")
      assert {:error, {:already_tracked, "msg-2"}} = AckManager.track_incoming(am, "msg-2")
    end
  end

  describe "update/4" do
    test "updates stage", %{am: am} do
      AckManager.track_outgoing(am, "msg-1")
      assert {:ok, record} = AckManager.update(am, "msg-1", :fulfilled)
      assert record.stage == :fulfilled
    end

    test "updates with error_code and note", %{am: am} do
      AckManager.track_outgoing(am, "msg-1")

      assert {:ok, record} =
               AckManager.update(am, "msg-1", :failed, error_code: :timeout, note: "timed out")

      assert record.error_code == :timeout
      assert record.note == "timed out"
    end

    test "returns error for untracked message", %{am: am} do
      assert {:error, {:not_tracked, "nope"}} = AckManager.update(am, "nope", :fulfilled)
    end
  end

  describe "stages" do
    test "a final stage never changes and a late ACK is logged with both times", %{am: am} do
      for final <- [:fulfilled, :rejected, :failed, :timed_out], late <- [:read, :fulfilled] do
        id = "#{final}-#{late}"
        AckManager.track_outgoing(am, id)
        AckManager.update(am, id, final)

        log =
          capture_log(fn ->
            assert {:ok, %{stage: ^final, error_code: :unspecified}} =
                     AckManager.update(am, id, late, error_code: :late)
          end)

        assert log =~ id
        assert length(Regex.scan(~r/\d{4}-\d\d-\d\dT/, log)) == 2
      end
    end

    @tag :capture_log
    test "an earlier or unknown stage is ignored", %{am: am} do
      AckManager.track_outgoing(am, "m")
      assert {:ok, %{stage: :unspecified}} = AckManager.update(am, "m", 99)
      assert {:ok, %{stage: :read}} = AckManager.update(am, "m", :read)

      for stage <- [:received, :unspecified, 0, 7, 99, :other, nil] do
        assert {:ok, %{stage: :read}} = AckManager.update(am, "m", stage)
      end

      assert [%{message_id: "m"}] = AckManager.get_unacked(am)
    end

    test "the stage of a decoded ACK can be used", %{am: am} do
      AckManager.track_outgoing(am, "m")
      assert {:ok, %{stage: :received}} = AckManager.update(am, "m", :RECEIVED)
      assert {:ok, %{stage: :fulfilled}} = AckManager.update(am, "m", :FULFILLED)
      assert AckManager.get_unacked(am) == []
    end
  end

  describe "the limit" do
    test "finished records make room, unfinished ones do not", %{am: am} do
      for n <- 1..9_999, do: AckManager.track_outgoing(am, n)
      AckManager.track_outgoing(am, :kept)
      for n <- [5, 3], do: AckManager.update(am, n, :fulfilled)

      # A duplicate is refused before anything is removed.
      assert {:error, {:already_tracked, 5}} = AckManager.track_outgoing(am, 5)
      assert {:error, {:already_tracked, 3}} = AckManager.track_outgoing(am, 3)
      assert {:error, {:already_tracked, 1}} = AckManager.track_outgoing(am, 1)
      assert AckManager.count(am) == 10_000

      assert {:ok, _} = AckManager.track_outgoing(am, :a)
      assert {:ok, _} = AckManager.track_incoming(am, :b)

      assert {:error, %Sw4rm.Error.BufferFull{max_size: 10_000}} =
               AckManager.track_outgoing(am, :c)

      # In the order in which they finished.
      assert AckManager.remove(am, 5) == nil
      assert AckManager.remove(am, 3) == nil
      assert AckManager.count(am) == 10_000
      assert %{stage: :unspecified} = AckManager.remove(am, 1)
      assert {:ok, _} = AckManager.track_outgoing(am, :c)
    end
  end

  describe "get_unacked/2" do
    test "returns non-terminal messages", %{am: am} do
      AckManager.track_outgoing(am, "msg-1")
      AckManager.track_outgoing(am, "msg-2")
      AckManager.update(am, "msg-2", :fulfilled)

      unacked = AckManager.get_unacked(am)
      assert length(unacked) == 1
      assert hd(unacked).message_id == "msg-1"
    end

    test "filters by direction", %{am: am} do
      AckManager.track_outgoing(am, "msg-1")
      AckManager.track_incoming(am, "msg-2")

      assert length(AckManager.get_unacked(am, :out)) == 1
      assert length(AckManager.get_unacked(am, :in)) == 1
    end
  end

  describe "remove/2" do
    test "removes tracked message", %{am: am} do
      AckManager.track_outgoing(am, "msg-1")
      record = AckManager.remove(am, "msg-1")
      assert record.message_id == "msg-1"
      assert AckManager.count(am) == 0
    end

    test "returns nil for missing", %{am: am} do
      assert AckManager.remove(am, "nope") == nil
    end
  end

  describe "reconcile_stale/1" do
    test "returns stale non-terminal records", %{am: am} do
      AckManager.track_outgoing(am, "msg-old")
      # Wait for the record to age past the 1-second timeout
      Process.sleep(1100)
      AckManager.track_outgoing(am, "msg-new")

      stale = AckManager.reconcile_stale(am)
      assert length(stale) == 1
      assert hd(stale).message_id == "msg-old"
      assert hd(stale).stage == :timed_out
      assert hd(stale).error_code == :ack_timeout
      assert AckManager.reconcile_stale(am) == []
    end

    test "a message that was received has not timed out", %{am: am} do
      AckManager.track_outgoing(am, "out")
      AckManager.update(am, "out", :received)
      AckManager.track_incoming(am, "in")
      Process.sleep(1100)

      assert [%{stage: :received}, %{stage: :received}] = AckManager.reconcile_stale(am)
      assert length(AckManager.reconcile_stale(am)) == 2
    end

    test "excludes terminal records from stale", %{am: am} do
      AckManager.track_outgoing(am, "msg-done")
      Process.sleep(1100)
      AckManager.update(am, "msg-done", :fulfilled)

      assert AckManager.reconcile_stale(am) == []
    end
  end

  describe "count/1" do
    test "returns number of tracked messages", %{am: am} do
      assert AckManager.count(am) == 0
      AckManager.track_outgoing(am, "msg-1")
      assert AckManager.count(am) == 1
    end
  end
end
