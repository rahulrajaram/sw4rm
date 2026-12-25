defmodule Sw4rm.SchedulerTest do
  use ExUnit.Case, async: true

  alias Sw4rm.Clients.Scheduler
  alias Sw4rm.Proto.Scheduler.{SchedulerService, SubmitTaskRequest, SubmitTaskResponse}
  alias Sw4rm.Test.GrpcPeer

  test "only priorities from -19 to 20 are sent" do
    test = self()

    peer =
      GrpcPeer.start(SchedulerService.Service, %{
        submit_task: fn request, _call ->
          send(test, {:priority, request.priority})
          %SubmitTaskResponse{accepted: true}
        end
      })

    submit = &Scheduler.submit_task(%SubmitTaskRequest{priority: &1}, endpoint: peer.address)

    for priority <- [-19, 0, 20] do
      assert {:ok, %{accepted: true}} = submit.(priority)
      assert_received {:priority, ^priority}
    end

    for priority <- [-20, 21, 100] do
      assert {:error, %Sw4rm.Error.Validation{field: "priority"}} = submit.(priority)
    end

    refute_received {:priority, _}
  end
end
