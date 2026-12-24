import { keepPreviousData, useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { documentsService } from '@/services/documents'
import type { DocumentStatus } from '@/types'

export const documentKeys = {
  all: ['documents'] as const,
  lists: () => [...documentKeys.all, 'list'] as const,
  list: (filters: Record<string, unknown>) => [...documentKeys.lists(), filters] as const,
  details: () => [...documentKeys.all, 'detail'] as const,
  detail: (id: string) => [...documentKeys.details(), id] as const,
  status: (id: string) => [...documentKeys.all, 'status', id] as const,
}

export function useDocumentList(params: {
  page?: number
  limit?: number
  status?: DocumentStatus
  document_type?: string
  q?: string
  created_from?: string
  created_to?: string
  activity?: 'parsed' | 'extracted' | 'unparsed'
} = {}) {
  return useQuery({
    queryKey: documentKeys.list(params),
    queryFn: () => documentsService.list(params),
    staleTime: 30000,
    placeholderData: keepPreviousData,
    refetchInterval: (query) => {
      const items = query.state.data?.items ?? []
      const active = items.some(
        (item) => item.status === 'queued' || item.status === 'processing'
      )
      return active ? 3000 : false
    },
  })
}

export function useDeleteDocument() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (documentId: string) => documentsService.delete(documentId),
    onMutate: async (documentId: string) => {
      await queryClient.cancelQueries({ queryKey: documentKeys.lists() })

      const previousQueries = queryClient.getQueriesData({ queryKey: documentKeys.lists() })

      queryClient.setQueriesData(
        { queryKey: documentKeys.lists() },
        (oldData: { items: Array<{ id: string }>; total: number } | undefined) => {
          if (!oldData) return oldData
          return {
            ...oldData,
            items: oldData.items.filter((doc) => doc.id !== documentId),
            total: Math.max(0, oldData.total - 1),
          }
        }
      )

      return { previousQueries }
    },
    onError: (_err, _documentId, context) => {
      if (context?.previousQueries) {
        context.previousQueries.forEach(([queryKey, data]) => {
          queryClient.setQueryData(queryKey, data)
        })
      }
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: documentKeys.lists() })
    },
  })
}

export function useRenameDocument() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: async ({ documentId, displayName }: { documentId: string; displayName: string }) => {
      return documentsService.rename(documentId, displayName)
    },
    onSuccess: (_, { documentId }) => {
      queryClient.invalidateQueries({ queryKey: documentKeys.status(documentId) })
      queryClient.invalidateQueries({ queryKey: documentKeys.lists() })
    },
  })
}
