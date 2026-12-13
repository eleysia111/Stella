/** 联系人目录仅使用服务端分页。 */
import { defineStore } from 'pinia'
import { ref } from 'vue'
import { contactsService, Contact } from '@/api/contacts'
import { useCatalogActions } from './scopedCatalog'

export const useContactsStore = defineStore('contacts', () => {
  const contacts = ref<Contact[]>([])
  const currentPage = ref(1)
  const pageSize = ref(20)
  const totalCount = ref(0)
  const isLoading = ref(false)
  const isSaving = ref(false)
  const error = ref<string | null>(null)
  const searchQuery = ref('')

  const catalog = useCatalogActions<Contact>(
    { items: contacts, currentPage, pageSize, totalCount, isLoading, isSaving, error },
    (context, page, size, signal) => contactsService.getContactsList({
      role_id: context.role_id, page, pageSize: size, search: searchQuery.value
    }, signal)
  )

  const fetchContacts = () => catalog.load()
  const addContact = (contact: Omit<Contact, 'id' | 'createdAt' | 'updatedAt'>) =>
    catalog.mutate(context => contactsService.createContact({ ...contact, role_id: context.role_id } as any))
  const updateContact = (id: string, updates: Partial<Contact>) =>
    catalog.mutate(context => contactsService.updateContact(id, { ...updates, role_id: context.role_id } as any))
  const deleteContact = (id: string) => catalog.mutate(() => contactsService.deleteContact(id))

  return {
    contacts, currentPage, pageSize, totalCount, isLoading, isSaving, error, searchQuery,
    fetchContacts, getList: fetchContacts,
    addContact, createContact: addContact, updateContact, deleteContact,
    clearError: () => { error.value = null }
  }
})
